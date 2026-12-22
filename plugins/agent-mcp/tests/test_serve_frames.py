from __future__ import annotations

import asyncio
import io
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agent_mcp import __main__ as cli
from agent_mcp import incoming, ipc, sockio, watchdog
from agent_mcp.config import load_config
from agent_mcp.custody_connector import BackendConnector
from agent_mcp.custody_session import CustodySession
from agent_mcp.custody_wire import MAX_FRAME
from agent_mcp.serve import Server

_LIMIT_ENV = "AGENT_MCP_IPC_MAX_FRAME_BYTES"
_LIMIT = 8192
_LARGE = 100 * 1024
_CHILD = """
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    result = {}
    if request["method"] == "initialize":
        result = {"protocolVersion": "2025-06-18", "capabilities": {},
                  "serverInfo": {"name": "frame-fixture", "version": "1"}}
    elif request["method"] == "tools/call":
        size = request["params"]["arguments"].get("size", 3)
        result = {"content": [{"type": "text", "text": "x" * size}]}
    elif request["method"] == "tools/list":
        result = {"tools": [
            {"name": f"tool_{i}", "description": "d" * 1024,
             "inputSchema": {"type": "object"}} for i in range(100)
        ]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


def _wire(obj: dict[str, Any]) -> bytes:
    return (json.dumps(obj) + "\n").encode()


@asynccontextmanager
async def _host(tmp_path: Path) -> AsyncIterator[tuple[Server, Path, str]]:
    sock = tmp_path / "serve.sock"
    bridge = tmp_path / "bridge.json"
    bridge.write_bytes(_wire({
        "server": {"type": "stdio", "command": [sys.executable, "-c", _CHILD]},
        "auth": {"kind": "none"},
    }))
    host = Server(sock, enable_lease=False)
    task = asyncio.create_task(host.serve_forever())

    async def ready() -> None:
        while not ipc.serve_socket_if_available(str(sock)):
            await asyncio.sleep(0.01)

    try:
        await asyncio.wait_for(ready(), 5)
        yield host, sock, str(bridge)
    finally:
        host.stop()
        await asyncio.wait_for(task, 10)


async def _rpc(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, mid: int,
               method: str, params: dict[str, Any]) -> dict[str, Any]:
    writer.write(_wire({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}))
    await writer.drain()
    reply: dict[str, Any] = json.loads(await asyncio.wait_for(reader.readline(), 10))
    assert reply["id"] == mid
    return reply


@pytest.mark.parametrize(
    ("raw", "expected", "warns"),
    [(None, MAX_FRAME, False), ("", MAX_FRAME, False), ("8192", 8192, False),
     ("invalid", MAX_FRAME, True), ("0", MAX_FRAME, True), ("-1", MAX_FRAME, True),
     ("1", MAX_FRAME, True), (str(MAX_FRAME + 1), MAX_FRAME, True)],
)
def test_ipc_frame_limit(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    raw: str | None, expected: int, warns: bool,
) -> None:
    if raw is None:
        monkeypatch.delenv(_LIMIT_ENV, raising=False)
    else:
        monkeypatch.setenv(_LIMIT_ENV, raw)
    assert ipc.ipc_frame_limit() == expected
    assert (_LIMIT_ENV in caplog.text) is warns


@pytest.mark.parametrize("use_unix", [False, True])
async def test_connect_propagates_default_configured_and_explicit_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, use_unix: bool,
) -> None:
    handle = tmp_path / "serve.sock"
    ipc._endpoint_path(handle).write_bytes(_wire({"port": 12345}))
    monkeypatch.setattr(ipc, "_HAS_AF_UNIX", use_unix)
    monkeypatch.delenv(_LIMIT_ENV, raising=False)
    dial = AsyncMock(return_value=(object(), object()))
    endpoint: tuple[str] | tuple[str, int]
    if use_unix:
        monkeypatch.setattr(asyncio, "open_unix_connection", dial, raising=False)
        endpoint = (str(handle),)
    else:
        monkeypatch.setattr(asyncio, "open_connection", dial)
        endpoint = ("127.0.0.1", 12345)

    await ipc._connect(handle)
    dial.assert_awaited_with(*endpoint, limit=MAX_FRAME)
    monkeypatch.setenv(_LIMIT_ENV, str(_LIMIT))
    await ipc._connect(handle)
    dial.assert_awaited_with(*endpoint, limit=_LIMIT)
    await ipc._connect(handle, limit=MAX_FRAME)
    dial.assert_awaited_with(*endpoint, limit=MAX_FRAME)


async def test_large_warm_call_and_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_LIMIT_ENV, raising=False)
    async with _host(tmp_path) as (_, sock, bridge):
        response = await ipc.call_via_socket(sock, bridge, "echo", {"size": _LARGE})
        assert response["ok"] and response["content"] == "x" * _LARGE
        response = await ipc.list_tools_via_socket(sock, bridge)
        assert response["ok"]
        assert response["tools"] == [
            {"name": f"tool_{i}", "description": "d" * 1024,
             "inputSchema": {"type": "object"}} for i in range(100)
        ]


@pytest.mark.parametrize("configured", [False, True])
async def test_attached_large_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: bool,
) -> None:
    if configured:
        monkeypatch.setenv(_LIMIT_ENV, str(_LIMIT))
    else:
        monkeypatch.delenv(_LIMIT_ENV, raising=False)
    async with _host(tmp_path) as (_, sock, bridge):
        reader, writer = await ipc.open_attached_session(sock, bridge)
        try:
            await _rpc(reader, writer, 1, "initialize", {})
            reply = await _rpc(reader, writer, 2, "tools/call",
                               {"name": "echo", "arguments": {"size": _LARGE}})
            if configured:
                assert reply["error"]["message"] == f"response exceeds IPC frame limit ({_LIMIT} bytes)"
                reply = await _rpc(reader, writer, 3, "tools/call",
                                   {"name": "echo", "arguments": {}})
            assert reply["result"]["content"][0]["text"] == "x" * (3 if configured else _LARGE)
        finally:
            await ipc.aclose_writer(writer)


async def test_pump_forwards_large_attached_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(_LIMIT_ENV, raising=False)
    source = io.BytesIO(_wire({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "echo", "arguments": {"size": _LARGE}},
    }))
    output = io.BytesIO()
    monkeypatch.setattr(sockio, "sys", SimpleNamespace(
        stdin=SimpleNamespace(buffer=source), stdout=SimpleNamespace(buffer=output)))
    monkeypatch.setattr(watchdog, "reap_descendants_on_exit", lambda: None)
    monkeypatch.setattr(watchdog, "install_parent_death_watchdog", lambda stop: None)

    def forward(sock: Path, bridge: str) -> None:
        with sockio.attach(sock, bridge) as conn:
            conn.settimeout(5)
            sockio.pump(conn)

    async with _host(tmp_path) as (_, sock, bridge):
        await asyncio.to_thread(forward, sock, bridge)
    reply = json.loads(output.getvalue())
    assert reply["id"] == 1
    assert reply["result"]["content"][0]["text"] == "x" * _LARGE


async def test_server_returns_bounded_call_error_without_cold_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(_LIMIT_ENV, str(_LIMIT))
    async with _host(tmp_path) as (_, sock, bridge):
        monkeypatch.setenv("AGENT_MCP_SERVE_SOCKET", str(sock))

        async def unexpected_cold_call(*args: object) -> None:
            pytest.fail("the warm tool call must not be replayed")

        monkeypatch.setattr(cli, "_run_call", unexpected_cold_call)
        args = cli.build_parser().parse_args(["call", bridge, "echo", json.dumps({"size": _LARGE})])
        assert await asyncio.to_thread(args.func, args) == 1
        assert capsys.readouterr().err.strip() == (
            f"agent-mcp call: response exceeds IPC frame limit ({_LIMIT} bytes)")
        normal = await ipc.call_via_socket(sock, bridge, "echo", {})
        assert normal["ok"] and normal["content"] == "xxx"


@pytest.mark.parametrize("op", ["call", "list", "attach", "ping"])
async def test_client_rejects_oversize_response_and_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, op: str,
) -> None:
    monkeypatch.setenv(_LIMIT_ENV, str(_LIMIT))
    monkeypatch.setattr(ipc, "_HAS_AF_UNIX", False)
    handle = tmp_path / "raw.sock"
    connections: asyncio.Queue[list[str]] = asyncio.Queue()

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ops: list[str] = []
        try:
            ops.append(json.loads(await reader.readline())["op"])
            if op != "ping" or normal:
                writer.write(_wire({"ok": True, "pong": True, "configuration_context": 1}))
                await writer.drain()
                line = await reader.readline()
                if not line:
                    return
                ops.append(json.loads(line)["op"])
            reply = {"ok": True, "content": "xxx" if normal else "x" * (_LIMIT + 1)}
            writer.write(_wire(reply))
            await writer.drain()
            await reader.read()
        finally:
            await ipc.aclose_writer(writer)
            connections.put_nowait(ops)

    normal = False
    server = await asyncio.start_server(accept, "127.0.0.1", 0)
    ipc._endpoint_path(handle).write_bytes(_wire({"port": server.sockets[0].getsockname()[1]}))
    async with server:
        if op == "call":
            with pytest.raises(incoming.OutcomeUnknown, match="IPC frame limit.*no cold replay"):
                await ipc.call_via_socket(handle, "bridge", "echo", {})
        elif op == "list":
            with pytest.raises(OSError, match="response exceeds IPC frame limit"):
                await ipc.list_tools_via_socket(handle, "bridge")
        elif op == "attach":
            with pytest.raises(OSError, match="attach ack exceeds IPC frame limit"):
                await ipc.open_attached_session(handle, "bridge")
        else:
            with pytest.raises(OSError, match="capability response exceeds IPC frame limit") as exc:
                await ipc.call_via_socket(handle, "bridge", "echo", {})
            assert not isinstance(exc.value, incoming.OutcomeUnknown)
        assert await asyncio.wait_for(connections.get(), 5) == (
            ["ping"] if op == "ping" else ["ping", op])
        normal = True
        response = await ipc.call_via_socket(handle, "bridge", "echo", {})
        assert response == {"ok": True, "content": "xxx"}
        assert await asyncio.wait_for(connections.get(), 5) == ["ping", "call"]


@pytest.mark.parametrize("attached", [False, True])
async def test_oversize_request_closes_connection_but_not_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, attached: bool,
) -> None:
    monkeypatch.setenv(_LIMIT_ENV, str(_LIMIT))
    async with _host(tmp_path) as (host, sock, bridge):
        if attached:
            reader, writer = await ipc.open_attached_session(sock, bridge)
            assert host.attached == 1
        else:
            reader, writer, _ = await ipc._connect(sock)
        try:
            if not attached:
                # The last byte counts toward the limit, including on loopback TCP.
                writer.write(b" " * _LIMIT + b"\n")
            else:
                writer.write(b" " * (_LIMIT + 1) + b"\n")
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), 5)
            if not attached:
                assert json.loads(line) == {
                    "ok": False, "error": f"request exceeds IPC frame limit ({_LIMIT} bytes)"}
                line = await asyncio.wait_for(reader.readline(), 5)
            assert line == b""
        finally:
            await ipc.aclose_writer(writer)
        assert host.attached == 0
        assert "request exceeds IPC frame limit" in caplog.text
        normal = await ipc.call_via_socket(sock, bridge, "echo", {})
        assert normal["ok"] and normal["content"] == "xxx"


async def test_custody_backend_retains_max_frame_when_ipc_limit_is_lowered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    min_limit = 1024
    monkeypatch.setenv(_LIMIT_ENV, str(min_limit))
    generation = "selected-" + ("v" * 900)
    root = tmp_path / "installation"
    root.mkdir()
    (root / "current-version").write_text(generation, encoding="utf-8")
    monkeypatch.setattr(incoming, "launch_generation", lambda: generation)

    sock = tmp_path / "serve.sock"
    bridge = tmp_path / "bridge.json"
    bridge.write_bytes(_wire({
        "server": {"type": "stdio", "command": [sys.executable, "-c", _CHILD]},
        "auth": {"kind": "none"},
    }))
    host = Server(sock, enable_lease=False, version=generation)
    host._runtime_root = root
    task = asyncio.create_task(host.serve_forever())

    async def ready() -> None:
        while not ipc.serve_socket_if_available(str(sock)):
            await asyncio.sleep(0.01)

    output: list[dict[str, Any]] = []
    seen_reply_sizes: dict[str, int] = {}
    cfg = load_config(str(bridge))
    connector = BackendConnector(sock, str(bridge), root, cfg, timeout=5)
    orig_exchange = connector._exchange

    async def padded_exchange(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        token: str | None, request: dict[str, Any],
    ) -> dict[str, Any]:
        op = str(request.get("op", ""))
        if op == "backend":
            request = {**request, "padding": "p" * (min_limit + 512)}
            assert len(_wire(request)) > min_limit
        reply = await orig_exchange(reader, writer, token, request)
        seen_reply_sizes[op] = len(_wire(reply))
        return reply

    monkeypatch.setattr(connector, "_exchange", padded_exchange)
    owner: Any = cast(Any, CustodySession)(cfg, output.append)
    try:
        await asyncio.wait_for(ready(), 5)
        await owner.start(connector)
        assert seen_reply_sizes["ping"] > min_limit
        assert seen_reply_sizes["backend"] > min_limit
        await owner.submit({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "echo", "arguments": {"size": _LIMIT * 3}},
        })

        async def got_reply() -> None:
            while not any(msg.get("id") == 1 for msg in output):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(got_reply(), 10)
        reply = next(msg for msg in output if msg.get("id") == 1)
        assert reply["result"]["content"][0]["text"] == "x" * (_LIMIT * 3)
    finally:
        await owner.close()
        host.stop()
        await asyncio.wait_for(task, 10)
