"""The versioned single-attempt entry point must not replay inference."""

from __future__ import annotations

import asyncio
import sys
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge import decision_client
from agent_bridge.decision_client import DecisionRpcError, PersistentDecisionClient
from agent_bridge.decision_config import DecisionRouterConfig
from agent_bridge.routes.decisions import close_decision_runtime, router


@pytest.mark.parametrize(("kind", "status"), [
    ("timeout", 503), ("unavailable", 503), ("rateLimited", 429),
])
def test_single_attempt_http_never_retries_or_falls_back(
    monkeypatch: pytest.MonkeyPatch, kind: str, status: int,
) -> None:
    app = FastAPI()
    app.include_router(router)
    decision = PersistentDecisionClient(DecisionRouterConfig(
        max_retries=2, fallback_model="other-model",
    ))
    app.state.decision_client = decision
    calls: list[str] = []

    async def refuse(
        method: str, params: dict[str, Any], *, timeout_s: float, admission_deadline: float,
    ) -> dict[str, Any]:
        assert method == "decisions.ask" and timeout_s <= 2.5
        assert admission_deadline > 0.0
        calls.append(params["model"])
        raise DecisionRpcError("fixture failure", kind=kind)

    monkeypatch.setattr(decision, "_send_once_locked", refuse)
    with TestClient(app) as client:
        response = client.post("/api/v1/decisions/ask-once", json={
            "context": {"kind": "json", "value": {}},
            "questions": [{"name": "ready", "kind": "boolean"}],
            "timeout_ms": 250,
        })
    assert response.status_code == status
    assert response.json()["detail"]["kind"] == kind
    assert len(calls) == 1


def test_single_attempt_exposes_its_own_timeout_contract() -> None:
    app = FastAPI()
    app.include_router(router)
    schema = app.openapi()["components"]["schemas"]
    assert schema["SingleDecisionAskRequest"]["properties"]["timeout_ms"]["maximum"] == 2500
    payload = {
        "context": {"kind": "json", "value": {}},
        "questions": [{"name": "ready", "kind": "boolean"}],
        "timeout_ms": 2501,
    }
    with TestClient(app) as client:
        response = client.post("/api/v1/decisions/ask-once", json=payload)
        assert response.status_code == 422
        assert not hasattr(app.state, "decision_client")


@pytest.mark.asyncio
async def test_partial_frame_timeout_does_not_reuse_stream_during_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = PersistentDecisionClient(DecisionRouterConfig())
    dirty_stream = asyncio.StreamReader()
    dirty_stream.feed_data(b"Content-Length: 31\r\n\r\n{")
    clean_stream = asyncio.StreamReader()
    response = b'{"id":2,"result":{"fresh":true}}'
    clean_stream.feed_data(f"Content-Length: {len(response)}\r\n\r\n".encode() + response)
    writes: list[str] = []

    async def drain() -> None:
        return None

    def process(name: str, stream: asyncio.StreamReader) -> Any:
        return SimpleNamespace(
            stdin=SimpleNamespace(write=lambda _: writes.append(name), drain=drain),
            stdout=stream, stderr=None, returncode=None, pid=None,
        )

    dirty = process("dirty", dirty_stream)
    clean = process("clean", clean_stream)
    client._proc = dirty
    cleanup_started, allow_cleanup = asyncio.Event(), asyncio.Event()
    next_request_waiting = asyncio.Event()
    cleanup = client._cleanup_process_locked

    async def settle() -> None:
        if client._proc is dirty:
            cleanup_started.set()
            await allow_cleanup.wait()
        client._proc = None

    async def spawn(*_args: Any, **_kwargs: Any) -> Any:
        return clean

    async def track_cleanup() -> None:
        if cleanup_started.is_set():
            next_request_waiting.set()
        await cleanup()

    monkeypatch.setattr(client, "_settle_process", settle)
    monkeypatch.setattr(client, "_cleanup_process_locked", track_cleanup)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    async def ask(timeout_ms: int) -> dict[str, Any]:
        return await client.ask_once(context={}, questions=[], timeout_ms=timeout_ms)

    with pytest.raises(DecisionRpcError, match="exceeded its deadline"):
        await ask(10)
    await asyncio.wait_for(cleanup_started.wait(), timeout=0.5)
    assert cleanup_started.is_set() and not client.running
    next_request = asyncio.create_task(ask(800))
    try:
        await asyncio.wait_for(next_request_waiting.wait(), timeout=0.5)
        assert writes == ["dirty"] and not next_request.done()
    finally:
        allow_cleanup.set()
    assert await next_request == {"fresh": True}
    assert writes == ["dirty", "clean"]
    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("delay_at", ["lock", "startup"])
async def test_no_rpc_frame_is_sent_after_deadline(
    monkeypatch: pytest.MonkeyPatch, delay_at: str,
) -> None:
    client = PersistentDecisionClient(DecisionRouterConfig())
    now = 10.0
    writes: list[bytes] = []
    startup_calls = 0
    monkeypatch.setattr(decision_client, "time", SimpleNamespace(monotonic=lambda: now))

    async def startup() -> Any:
        nonlocal now, startup_calls
        startup_calls += 1
        now = 10.3
        return SimpleNamespace(
            stdin=SimpleNamespace(write=writes.append, drain=lambda: asyncio.sleep(0)),
            stdout=asyncio.StreamReader(),
        )

    monkeypatch.setattr(client, "_ensure_started_locked", startup)
    async with client._io_lock:
        request = asyncio.create_task(client.ask_once(context={}, questions=[], timeout_ms=250))
        await asyncio.sleep(0)
        if delay_at == "lock":
            now = 10.3
    with pytest.raises(DecisionRpcError, match="exceeded its deadline"):
        await request
    assert startup_calls == (delay_at == "startup")
    assert not writes


@pytest.mark.asyncio
async def test_upstream_error_returns_before_slow_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = PersistentDecisionClient(DecisionRouterConfig())
    stream = asyncio.StreamReader()
    payload = b'{"id":1,"error":{"message":"upstream unavailable","data":{"kind":"unavailable"}}}'
    stream.feed_data(f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload)
    writes: list[bytes] = []
    client._proc = SimpleNamespace(  # type: ignore[assignment]
        stdin=SimpleNamespace(write=writes.append, drain=lambda: asyncio.sleep(0)),
        stdout=stream, returncode=None,
    )
    entered, release = asyncio.Event(), asyncio.Event()

    async def cleanup() -> None:
        entered.set()
        await release.wait()
        client._proc = None

    monkeypatch.setattr(client, "_settle_process", cleanup)
    try:
        with pytest.raises(DecisionRpcError, match="upstream unavailable") as error:
            await client.ask_once(context={}, questions=[], timeout_ms=800)
        assert error.value.kind == "unavailable"
        await asyncio.wait_for(entered.wait(), timeout=0.5)
        assert not client.running and len(writes) == 1
    finally:
        release.set()
        await client.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process group cleanup")
async def test_process_table_cleanup_does_not_block_the_bridge_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = PersistentDecisionClient(DecisionRouterConfig())
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    client._proc = SimpleNamespace(  # type: ignore[assignment]
        returncode=0,
    )
    client._proc_pgid = 123
    client._proc_start_time = 1.0

    def scan(_pgid: int, _start: float) -> list[tuple[int, float]]:
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(2.0)
        return []

    monkeypatch.setattr(client, "_find_owned_pgrp_members", scan)
    closing = asyncio.create_task(client.close())
    try:
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        assert not closing.done()
    finally:
        release.set()
        await closing


@pytest.mark.asyncio
async def test_shutdown_joins_the_original_pending_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    client = PersistentDecisionClient(DecisionRouterConfig())
    app.state.decision_client = client
    client._proc = SimpleNamespace(returncode=0)  # type: ignore[assignment]
    entered, release = asyncio.Event(), asyncio.Event()
    cleanup_calls = 0

    async def cleanup() -> None:
        nonlocal cleanup_calls
        cleanup_calls += 1
        entered.set()
        await release.wait()
        client._proc = None

    monkeypatch.setattr(client, "_settle_process", cleanup)
    async with client._io_lock:
        original = client._start_cleanup_locked()
    assert original is not None
    await asyncio.wait_for(entered.wait(), timeout=1.0)
    shutdown = asyncio.create_task(close_decision_runtime(app))
    try:
        await asyncio.sleep(0)
        assert not shutdown.done() and cleanup_calls == 1
    finally:
        release.set()
        await shutdown
    assert original.done() and client._proc is None


@pytest.mark.asyncio
@pytest.mark.parametrize("close", [False, True])
async def test_failed_cleanup_keeps_stream_fenced_until_original_process_settles(
    monkeypatch: pytest.MonkeyPatch, close: bool,
) -> None:
    client = PersistentDecisionClient(DecisionRouterConfig())
    dirty: Any = SimpleNamespace(returncode=None)
    client._proc = dirty
    attempts = 0
    replacement: Any = SimpleNamespace(returncode=None, stderr=None, pid=None)

    async def settle() -> None:
        nonlocal attempts
        assert client._proc is dirty
        attempts += 1
        if attempts == 1:
            raise DecisionRpcError("fixture child has not exited")
        assert dirty.returncode == 0
        client._proc = None

    async def spawn(*_args: Any, **_kwargs: Any) -> Any:
        assert attempts == 2 and not close
        return replacement

    monkeypatch.setattr(client, "_settle_process", settle)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(DecisionRpcError, match="fixture child has not exited"):
        await client._cleanup_process_locked()
    assert not client.running and client._proc is dirty
    dirty.returncode = 0
    if close:
        await client.close()
        assert client._proc is None
    else:
        assert await client._ensure_started_locked() is replacement
    assert attempts == 2


@pytest.mark.asyncio
async def test_request_deadline_does_not_wait_for_cleanup_when_cancelled_during_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = PersistentDecisionClient(DecisionRouterConfig())
    entered_io, allow_cleanup = asyncio.Event(), asyncio.Event()
    writes: list[bytes] = []

    async def drain() -> None:
        return None

    dirty: Any = SimpleNamespace(
        stdin=SimpleNamespace(write=writes.append, drain=drain),
        stdout=asyncio.StreamReader(), returncode=None,
    )
    client._proc = dirty

    async def wait_for_frame(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        entered_io.set()
        await asyncio.Event().wait()
        raise AssertionError("test frame must be cancelled")

    async def slow_cleanup() -> None:
        await allow_cleanup.wait()
        client._proc = None

    monkeypatch.setattr(client, "_read_frame_locked", wait_for_frame)
    monkeypatch.setattr(client, "_settle_process", slow_cleanup)
    async with client._io_lock:
        request = asyncio.create_task(client.ask_once(context={}, questions=[], timeout_ms=30))
        await asyncio.sleep(0)
        assert not entered_io.is_set()
    try:
        await asyncio.wait_for(entered_io.wait(), timeout=0.3)
        with pytest.raises(DecisionRpcError, match="exceeded its deadline"):
            await asyncio.wait_for(asyncio.shield(request), timeout=0.9)
        assert client._proc is dirty and len(writes) == 1
        assert client._io_lock.locked() or not client.running
    finally:
        allow_cleanup.set()
        await client.close()
