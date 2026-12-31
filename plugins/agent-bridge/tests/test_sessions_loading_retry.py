"""Clients ride out a passive cutover successor's ``sessions_loading`` refusal.

A passive frontend refuses session requests with 503 ``sessions_loading``
until its predecessor exits, which can outlast the 30 s drain grace. Clients
keep retrying that one refusal for a longer window; every other refusal keeps
its existing behaviour.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from agent_bridge import acp_connect
from agent_bridge.client import BridgeClient, BridgeClientError, BridgeConnectionError

BASE = "http://127.0.0.1:57585"
LOADING = {"detail": "agent-bridge is draining for a redeploy; retry shortly.",
           "code": "sessions_loading"}
DRAINING = {"detail": "agent-bridge is draining for a redeploy; retry shortly."}


class _FakeResp:
    status = 200

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps({"items": []}).encode()


def _refusal(payload: dict[str, str]) -> urllib.error.HTTPError:
    body = io.BytesIO(json.dumps(payload).encode())
    headers: Any = {"Retry-After": "1"}
    return urllib.error.HTTPError(f"{BASE}/api/v1/sessions", 503, "Unavailable", headers, body)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """A fake monotonic clock that only ``time.sleep`` advances; records the sleeps."""
    now = [1000.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", sleep)
    return sleeps


def _serve(answers: Iterator[Any]) -> Any:
    def urlopen(req: urllib.request.Request, timeout: float | None = None) -> _FakeResp:
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return _FakeResp()

    return patch("agent_bridge.client.urllib.request.urlopen", side_effect=urlopen)


def test_retries_sessions_loading_past_the_restart_grace(clock: list[float]) -> None:
    client = BridgeClient(BASE, "tok")
    answers = iter([*(_refusal(LOADING) for _ in range(90)), _FakeResp()])
    with _serve(answers):
        assert client._request("GET", "/api/v1/sessions") == {"items": []}
    assert sum(clock) == 90.0 > 30.0
    assert set(clock) == {1.0}


def test_sessions_loading_retry_is_bounded(clock: list[float]) -> None:
    client = BridgeClient(BASE, "tok")
    with _serve(iter(_refusal(LOADING) for _ in range(1000))):
        with pytest.raises(BridgeClientError) as refused:
            client._request("GET", "/api/v1/sessions")
    assert refused.value.status == 503
    assert 290.0 <= sum(clock) < 300.0


def test_ordinary_drain_refusal_keeps_the_restart_grace(clock: list[float]) -> None:
    client = BridgeClient(BASE, "tok")
    with _serve(iter(_refusal(DRAINING) for _ in range(1000))):
        with pytest.raises(BridgeClientError) as refused:
            client._request("GET", "/api/v1/sessions")
    assert refused.value.status == 503
    assert sum(clock) <= 30.0


def test_no_retry_client_gets_no_loading_window(clock: list[float]) -> None:
    client = BridgeClient(BASE, "tok", connect_grace=0.0)
    with _serve(iter([_refusal(LOADING)])):
        with pytest.raises(BridgeClientError):
            client._request("GET", "/api/v1/sessions")
    assert clock == []


def test_stream_treats_sessions_loading_as_reconnectable() -> None:
    client = BridgeClient(BASE, "tok")
    with _serve(iter([_refusal(LOADING)])):
        with pytest.raises(BridgeConnectionError):
            client._stream_sse("/api/v1/sessions/s1/events")
    with _serve(iter([_refusal(DRAINING)])):
        with pytest.raises(BridgeClientError):
            client._stream_sse("/api/v1/sessions/s1/events")


_WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _http_refusal(status: str, payload: dict[str, str]) -> bytes:
    body = json.dumps(payload).encode()
    head = (f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nRetry-After: 1\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n")
    return head.encode() + body


class _Stalled(bytes):
    """A refusal whose body never finishes: the connection stays open."""


def _stalled_refusal(status: str) -> _Stalled:
    head = (f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
            f"Content-Length: 4096\r\n\r\n")
    return _Stalled(head.encode() + b'{"detail": ')


def _accept(request: bytes) -> bytes:
    key = next(line.split(b":", 1)[1].strip() for line in request.split(b"\r\n")
               if line.lower().startswith(b"sec-websocket-key:"))
    token = base64.b64encode(hashlib.sha1(key + _WS_GUID).digest()).decode()  # noqa: S324
    return (f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Accept: {token}\r\n"
            f"Sec-WebSocket-Protocol: acp.v1\r\n\r\n").encode()


def _relay(plans: list[bytes | None], monkeypatch: pytest.MonkeyPatch) -> tuple[int, list[float]]:
    """Run ``acp-connect`` against a server answering each handshake per ``plans``.

    ``None`` accepts the upgrade; bytes are a raw HTTP refusal (``_Stalled``
    holds the connection open after it).
    """
    sleeps: list[float] = []
    now = [0.0]
    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    # Only acp-connect sees the fake clock; the event loop keeps real time.
    monkeypatch.setattr(
        acp_connect, "time", SimpleNamespace(monotonic=lambda: now[0]), raising=False,
    )
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"")))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(buffer=io.BytesIO()))
    pending = iter(plans)

    async def drain(reader: asyncio.StreamReader) -> None:
        while await reader.read(65536):
            pass

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.readuntil(b"\r\n\r\n")
        plan = next(pending)
        writer.write(_accept(request) if plan is None else plan)
        await writer.drain()
        if plan is None:
            await drain(reader)
        elif isinstance(plan, _Stalled):
            # Bounded so a client that hangs fails the test instead of the run.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(drain(reader), 12)
        writer.close()

    async def run() -> int:
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            return await asyncio.wait_for(
                acp_connect._relay(f"ws://127.0.0.1:{port}/acp/session/s1", None), 10,
            )

    return asyncio.run(run()), sleeps


def test_acp_connect_retries_a_sessions_loading_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    loading = _http_refusal("503 Service Unavailable", LOADING)
    rc, sleeps = _relay([loading, loading, loading, loading, None], monkeypatch)
    assert rc == 0
    assert sleeps == [0.5, 1.0, 2.0, 2.0]


@pytest.mark.parametrize(
    ("status", "payload"),
    [("403 Forbidden", {"detail": "forbidden"}), ("503 Service Unavailable", DRAINING)],
)
def test_acp_connect_other_refusals_stay_terminal(
    status: str, payload: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    rc, sleeps = _relay([_http_refusal(status, payload), None], monkeypatch)
    assert (rc, sleeps) == (1, [])


@pytest.mark.parametrize("status", ["401 Unauthorized", "503 Service Unavailable"])
def test_acp_connect_stalled_refusal_body_does_not_hang(
    status: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A non-503 refusal is terminal without reading its body; a 503 body is
    # read only within a bound, and an unreadable one is not a loading refusal.
    monkeypatch.setattr(acp_connect, "_REFUSAL_BODY_TIMEOUT_S", 0.2)
    started = time.monotonic()
    rc, sleeps = _relay([_stalled_refusal(status), None], monkeypatch)
    assert (rc, sleeps) == (1, [])
    assert time.monotonic() - started < 5.0


def test_acp_connect_loading_retry_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    loading = _http_refusal("503 Service Unavailable", LOADING)
    rc, sleeps = _relay([*(loading for _ in range(200)), None], monkeypatch)
    assert rc == 1
    assert 290.0 <= sum(sleeps) < 300.0


def test_acp_connect_unanswered_handshake_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    # The server accepts the connection but never answers the upgrade.
    monkeypatch.setattr(acp_connect, "_HANDSHAKE_TIMEOUT_S", 0.2)
    started = time.monotonic()
    rc, sleeps = _relay([_Stalled(b""), None], monkeypatch)
    assert (rc, sleeps) == (1, [])
    assert time.monotonic() - started < 5.0


def test_acp_connect_retry_handshake_stays_within_loading_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # After a loading refusal, an unanswered retry waits only for what is left
    # of the loading window (2.0 s here), not the full handshake bound.
    monkeypatch.setattr(acp_connect, "SESSIONS_LOADING_WINDOW_S", 2.5)
    loading = _http_refusal("503 Service Unavailable", LOADING)
    started = time.monotonic()
    rc, sleeps = _relay([loading, _Stalled(b""), None], monkeypatch)
    assert (rc, sleeps) == (1, [0.5])
    assert time.monotonic() - started < 5.0


def test_acp_connect_incomplete_loading_refusal_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The body parses as sessions_loading, but the server never finishes it.
    monkeypatch.setattr(acp_connect, "_REFUSAL_BODY_TIMEOUT_S", 0.2)
    body = json.dumps(LOADING).encode()
    head = (b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
            b"Content-Length: 4096\r\n\r\n")
    rc, sleeps = _relay([_Stalled(head + body), None], monkeypatch)
    assert (rc, sleeps) == (1, [])


def test_acp_connect_truncated_loading_refusal_is_not_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The body is cut off at the read cap, so it is not known to be complete.
    body = json.dumps(LOADING).encode()
    monkeypatch.setattr(acp_connect, "_REFUSAL_BODY_MAX", len(body) + 1)
    padded = body + b" " * 64
    head = (f"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(padded)}\r\nConnection: close\r\n\r\n").encode()
    rc, sleeps = _relay([head + padded, None], monkeypatch)
    assert (rc, sleeps) == (1, [])
