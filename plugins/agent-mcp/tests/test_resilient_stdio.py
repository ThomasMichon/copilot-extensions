"""Tests for resilient on-demand stdio upstream reconnect and catalog caching."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agent_mcp import execution_context, protocol
from agent_mcp.auth.base import NoneInjector
from agent_mcp.checkpoint import Binding, CheckpointRefused
from agent_mcp.config import BridgeConfig, ConfigError, parse_config
from agent_mcp.pipeline import UpstreamClient, UpstreamDisconnectedError
from agent_mcp.resilience import CatalogSnapshotStore
from agent_mcp.session import BridgeSession
from agent_mcp.transports.base import Transport
from agent_mcp.transports.stdio import StdioTransport

# A configurable synthetic stdio MCP server driven by a state directory:
# - appends its PID to ``spawns.log`` on every start
# - records every JSON-RPC method it receives to ``events-<spawn_idx>.jsonl``
# - reads ``mode.json`` (optional) to simulate:
#     * ``fail_on_start``: exit immediately with code 2 before serving
#     * ``crash_once_on_tool``: exit mid-flight on the first call to that tool
#       (marking ``crashed-<tool>.flag`` so the next spawn succeeds)
#     * ``extra_tools``: extra tool dicts appended to ``tools/list``
_SYNTHETIC_SERVER = textwrap.dedent(
    """
    import json, os, sys
    from pathlib import Path

    state_dir = Path(sys.argv[1])
    state_dir.mkdir(parents=True, exist_ok=True)
    spawns_log = state_dir / "spawns.log"
    with spawns_log.open("a", encoding="utf-8") as fh:
        fh.write(f"{os.getpid()}\\n")
    spawn_idx = len(spawns_log.read_text(encoding="utf-8").splitlines())
    events_file = state_dir / f"events-{spawn_idx}.jsonl"

    def read_mode():
        p = state_dir / "mode.json"
        if not p.exists():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    mode = read_mode()
    if mode.get("fail_on_start"):
        sys.exit(2)

    BASE_TOOLS = [
        {
            "name": "ro_annotated",
            "description": "Read-only tool declared via MCP annotation",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True},
        },
        {
            "name": "ro_allowlisted",
            "description": "Read-only tool matched via retry_read_only_tools",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "mutate_item",
            "description": "Mutating tool that must never replay mid-flight",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": False},
        },
        {
            "name": "self_exit",
            "description": "Exits cleanly right after replying (simulates idle drop)",
            "inputSchema": {"type": "object", "properties": {}},
        },
    ]

    def reply(obj):
        sys.stdout.write(json.dumps(obj) + "\\n")
        sys.stdout.flush()

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        with events_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(msg) + "\\n")

        mid = msg.get("id")
        method = msg.get("method")
        if method == "initialize":
            reply({
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "protocolVersion": (msg.get("params") or {}).get(
                        "protocolVersion", "2025-06-18"
                    ),
                    "capabilities": {"tools": {"listChanged": True}},
                    "serverInfo": {"name": "synthetic-mcp", "version": f"spawn-{spawn_idx}"},
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "ping":
            reply({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "tools/list":
            extra = read_mode().get("extra_tools") or []
            reply({"jsonrpc": "2.0", "id": mid, "result": {"tools": BASE_TOOLS + extra}})
        elif method == "tools/call":
            name = (msg.get("params") or {}).get("name", "")
            calls_log = state_dir / f"calls-{name}.log"
            with calls_log.open("a", encoding="utf-8") as fh:
                fh.write(f"spawn-{spawn_idx}\\n")

            cur_mode = read_mode()
            crash_target = cur_mode.get("crash_once_on_tool")
            crash_flag = state_dir / f"crashed-{name}.flag"
            if crash_target == name and not crash_flag.exists():
                crash_flag.write_text("1", encoding="utf-8")
                os._exit(1)

            if name == "self_exit":
                reply({
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "content": [{"type": "text", "text": f"bye-from-{spawn_idx}"}],
                        "isError": False,
                    },
                })
                sys.exit(0)

            reply({
                "jsonrpc": "2.0",
                "id": mid,
                "result": {
                    "content": [{"type": "text", "text": f"{name}:spawn-{spawn_idx}"}],
                    "isError": False,
                },
            })
        elif mid is not None:
            reply({"jsonrpc": "2.0", "id": mid, "result": {}})
    """
)


def _write_server(tmp_path: Path) -> tuple[Path, Path]:
    script = tmp_path / "synthetic_mcp.py"
    script.write_text(_SYNTHETIC_SERVER, encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return script, state


def _spawn_count(state: Path) -> int:
    p = state / "spawns.log"
    if not p.exists():
        return 0
    return len([line for line in p.read_text(encoding="utf-8").splitlines() if line.strip()])


def _events(state: Path, spawn_idx: int) -> list[dict[str, Any]]:
    p = state / f"events-{spawn_idx}.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def _calls(state: Path, tool_name: str) -> list[str]:
    p = state / f"calls-{tool_name}.log"
    if not p.exists():
        return []
    return [line for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


async def _wait_for(predicate: Callable[[], bool], *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(0.02)


async def _rpc(
    session: BridgeSession, out: list[dict[str, Any]], msg: dict[str, Any]
) -> dict[str, Any]:
    before = len(out)
    task = session.submit(msg)
    await asyncio.wait_for(task, timeout=10.0)
    mid = msg.get("id")
    for item in out[before:]:
        if item.get("id") == mid:
            return item
    raise AssertionError(f"no response for id={mid}; got {out[before:]!r}")


# ---------------------------------------------------------------------------
# Config parsing and validation
# ---------------------------------------------------------------------------


def test_resilience_config_defaults_preserve_existing_behavior() -> None:
    cfg = parse_config({
        "server": {"type": "stdio", "command": [sys.executable, "-c", "pass"]},
        "auth": {"kind": "none"},
    })
    assert cfg.server.reconnect == "none"
    assert cfg.server.lazy is False
    assert cfg.server.upstream_idle_timeout == 0.0
    assert cfg.server.catalog_cache.enabled is False
    assert cfg.server.retry_read_only_tools == []
    assert cfg.server.uses_resilient_stdio is False


def test_resilience_config_parses_all_options_and_validates() -> None:
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, "-c", "pass"],
            "reconnect": "on-demand",
            "lazy": True,
            "upstream_idle_timeout": 300,
            "catalog_cache": {"enabled": True, "path": "/tmp/cat.json", "ttl": 3600},
            "retry_read_only_tools": ["search_*", "status"],
        },
    })
    assert cfg.server.reconnect == "on-demand"
    assert cfg.server.lazy is True
    assert cfg.server.upstream_idle_timeout == 300.0
    assert cfg.server.catalog_cache.enabled is True
    assert cfg.server.catalog_cache.path == "/tmp/cat.json"
    assert cfg.server.catalog_cache.ttl == 3600.0
    assert cfg.server.retry_read_only_tools == ["search_*", "status"]
    assert cfg.server.uses_resilient_stdio is True

    # Boolean shorthand for catalog_cache is accepted.
    cfg_bool = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, "-c", "pass"],
            "reconnect": "on-demand",
            "catalog_cache": True,
        },
    })
    assert cfg_bool.server.catalog_cache.enabled is True


@pytest.mark.parametrize(
    "server_block,match",
    [
        ({"type": "stdio", "command": ["x"], "reconnect": "always"}, "server.reconnect"),
        ({"type": "http", "url": "https://example.invalid", "reconnect": "on-demand"}, "stdio"),
        ({"type": "http", "url": "https://example.invalid", "lazy": True}, "stdio"),
        ({"type": "stdio", "command": ["x"], "upstream_idle_timeout": -5}, "upstream_idle_timeout"),
        (
            {"type": "stdio", "command": ["x"], "upstream_idle_timeout": 60},
            "reconnect",
        ),
        (
            {"type": "stdio", "command": ["x"], "catalog_cache": {"enabled": True, "ttl": -1}},
            "catalog_cache.ttl",
        ),
    ],
)
def test_resilience_config_rejects_invalid_combinations(
    server_block: dict[str, Any], match: str
) -> None:
    with pytest.raises(ConfigError, match=match):
        parse_config({"server": server_block})


# ---------------------------------------------------------------------------
# Dead-child EOF signaling in StdioTransport + UpstreamClient
# ---------------------------------------------------------------------------


async def test_stdio_transport_signals_disconnect_and_fails_pending_futures() -> None:
    # Child exits immediately upon reading a line without sending a reply.
    child = "import sys\nsys.stdin.readline()\nsys.exit(7)\n"
    cfg = parse_config({
        "server": {"type": "stdio", "command": [sys.executable, "-c", child]},
        "auth": {"kind": "none"},
    })
    transport = StdioTransport(cfg, NoneInjector())
    disconnects: list[str] = []
    client = UpstreamClient(transport)
    client.on_disconnect(lambda reason: disconnects.append(reason))

    await transport.start()
    try:
        resp = await asyncio.wait_for(
            client.request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}}),
            timeout=5.0,
        )
        assert resp is not None
        assert "error" in resp
        assert "disconnected" in resp["error"]["message"].lower()
        assert transport.is_connected is False
        assert len(disconnects) == 1
        assert "7" in disconnects[0]
    finally:
        await transport.aclose()


# ---------------------------------------------------------------------------
# On-demand reconnect, local caching, and handshake replay
# ---------------------------------------------------------------------------


async def test_idle_drop_serves_cached_tools_and_reconnects_on_next_call(tmp_path: Path) -> None:
    script, state = _write_server(tmp_path)
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
            "reap": "tree",
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        init_resp = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "test"}},
        })
        assert init_resp["result"]["serverInfo"]["version"] == "spawn-1"
        await session.submit({"jsonrpc": "2.0", "method": "notifications/initialized"})

        list_resp = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
        })
        names = [t["name"] for t in list_resp["result"]["tools"]]
        assert "ro_annotated" in names

        # Trigger child exit (simulates SSH tunnel drop while idle).
        bye_resp = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "self_exit", "arguments": {}},
        })
        assert bye_resp["result"]["content"][0]["text"] == "bye-from-1"
        await _wait_for(lambda: session._transport is not None and not session._transport.is_connected)
        assert _spawn_count(state) == 1

        # While disconnected: ping and tools/list MUST succeed locally without spawning.
        ping_resp = await _rpc(session, out, {"jsonrpc": "2.0", "id": 4, "method": "ping"})
        assert ping_resp == {"jsonrpc": "2.0", "id": 4, "result": {}}

        cached_list = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {},
        })
        assert [t["name"] for t in cached_list["result"]["tools"]] == names
        assert _spawn_count(state) == 1

        # Next real tool call transparently respawns, replays handshake, and succeeds.
        call_resp = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        assert call_resp["result"]["content"][0]["text"] == "ro_annotated:spawn-2"
        assert _spawn_count(state) == 2

        spawn2_methods = [e.get("method") for e in _events(state, 2)]
        assert spawn2_methods[:2] == ["initialize", "notifications/initialized"]
        assert "tools/call" in spawn2_methods
    finally:
        await session.aclose()


# ---------------------------------------------------------------------------
# Idempotency-gated mid-flight retry
# ---------------------------------------------------------------------------


async def test_midflight_crash_retries_read_only_tools_but_never_mutating(tmp_path: Path) -> None:
    script, state = _write_server(tmp_path)
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
            "retry_read_only_tools": ["ro_allow*"],
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        await _rpc(session, out, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        await session.submit({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await _rpc(session, out, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})

        # 1. Tool annotated readOnlyHint=True crashes mid-flight -> retries once and succeeds.
        (state / "mode.json").write_text(
            json.dumps({"crash_once_on_tool": "ro_annotated"}), encoding="utf-8"
        )
        r1 = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        assert r1["result"]["content"][0]["text"] == "ro_annotated:spawn-2"
        assert _calls(state, "ro_annotated") == ["spawn-1", "spawn-2"]

        # 2. Allowlisted read-only tool crashes mid-flight -> retries once and succeeds.
        (state / "mode.json").write_text(
            json.dumps({"crash_once_on_tool": "ro_allowlisted"}), encoding="utf-8"
        )
        r2 = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "ro_allowlisted", "arguments": {}},
        })
        assert r2["result"]["content"][0]["text"] == "ro_allowlisted:spawn-3"
        assert _calls(state, "ro_allowlisted") == ["spawn-2", "spawn-3"]

        # 3. Mutating tool crashes mid-flight -> returns error WITHOUT replaying!
        (state / "mode.json").write_text(
            json.dumps({"crash_once_on_tool": "mutate_item"}), encoding="utf-8"
        )
        r3 = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "mutate_item", "arguments": {}},
        })
        assert "error" in r3
        assert "not replayed" in r3["error"]["message"].lower()
        assert _calls(state, "mutate_item") == ["spawn-3"]

        # Session remains alive: a subsequent explicit call reconnects and runs cleanly.
        (state / "mode.json").write_text(json.dumps({}), encoding="utf-8")
        r4 = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "mutate_item", "arguments": {}},
        })
        assert r4["result"]["content"][0]["text"] == "mutate_item:spawn-4"
        assert _calls(state, "mutate_item") == ["spawn-3", "spawn-4"]
    finally:
        await session.aclose()


# ---------------------------------------------------------------------------
# Failed reconnect returns error without terminating bridge; recovers later
# ---------------------------------------------------------------------------


async def test_failed_reconnect_keeps_bridge_alive_and_recovers(tmp_path: Path) -> None:
    script, state = _write_server(tmp_path)
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
        "timeout": 3.0,
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        await _rpc(session, out, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        await session.submit({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await _rpc(session, out, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})

        # Drop child, then make subsequent spawns fail immediately (offline).
        await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "self_exit", "arguments": {}},
        })
        await _wait_for(lambda: session._transport is not None and not session._transport.is_connected)
        (state / "mode.json").write_text(json.dumps({"fail_on_start": True}), encoding="utf-8")

        # Call fails with a JSON-RPC error, bridge stays alive.
        err = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        assert "error" in err

        # Cached tools/list and ping still work while offline.
        cached = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 5, "method": "tools/list", "params": {},
        })
        assert any(t["name"] == "ro_annotated" for t in cached["result"]["tools"])

        # Upstream comes back online -> next call succeeds.
        (state / "mode.json").write_text(json.dumps({}), encoding="utf-8")
        ok = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        assert ok["result"]["content"][0]["text"].startswith("ro_annotated:spawn-")
    finally:
        await session.aclose()


# ---------------------------------------------------------------------------
# Concurrent requests while disconnected coalesce onto one reconnect
# ---------------------------------------------------------------------------


async def test_concurrent_calls_while_disconnected_coalesce_one_spawn(tmp_path: Path) -> None:
    script, state = _write_server(tmp_path)
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
            "lazy": True,
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        await asyncio.sleep(0.15)
        assert _spawn_count(state) == 0
        t1 = session.submit({
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        t2 = session.submit({
            "jsonrpc": "2.0", "id": 11, "method": "tools/call",
            "params": {"name": "ro_allowlisted", "arguments": {}},
        })
        await asyncio.wait_for(asyncio.gather(t1, t2), timeout=10.0)
        by_id = {m["id"]: m for m in out if "id" in m}
        assert by_id[10]["result"]["content"][0]["text"] == "ro_annotated:spawn-1"
        assert by_id[11]["result"]["content"][0]["text"] == "ro_allowlisted:spawn-1"
        assert _spawn_count(state) == 1
    finally:
        await session.aclose()


# ---------------------------------------------------------------------------
# Upstream idle teardown (keeps bridge alive)
# ---------------------------------------------------------------------------


async def test_upstream_idle_timeout_reaps_child_and_respawns_on_call(tmp_path: Path) -> None:
    script, state = _write_server(tmp_path)
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
            "reap": "tree",
            "upstream_idle_timeout": 0.25,
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        await _rpc(session, out, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        await session.submit({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await _rpc(session, out, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert _spawn_count(state) == 1
        assert session._transport is not None
        assert session._transport.is_connected is True

        # Wait for upstream idle reap.
        await _wait_for(
            lambda: session._transport is not None and not session._transport.is_connected,
            timeout=3.0,
        )

        # Cached ping + tools/list do not respawn the upstream.
        assert (await _rpc(session, out, {"jsonrpc": "2.0", "id": 3, "method": "ping"}))["result"] == {}
        list_resp = await _rpc(session, out, {"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}})
        assert any(t["name"] == "ro_annotated" for t in list_resp["result"]["tools"])
        assert _spawn_count(state) == 1

        # Next real tool call respawns cleanly.
        call_resp = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        assert call_resp["result"]["content"][0]["text"] == "ro_annotated:spawn-2"
        assert _spawn_count(state) == 2
    finally:
        await session.aclose()


# ---------------------------------------------------------------------------
# Persisted catalog cache + notifications/tools/list_changed on refresh
# ---------------------------------------------------------------------------


async def test_persisted_catalog_cache_cold_start_and_list_changed_notification(
    tmp_path: Path,
) -> None:
    script, state = _write_server(tmp_path)
    cache_path = tmp_path / "catalog-cache.json"

    def _make_cfg(*, lazy: bool) -> BridgeConfig:
        return parse_config({
            "server": {
                "type": "stdio",
                "command": [sys.executable, str(script), str(state)],
                "reconnect": "on-demand",
                "lazy": lazy,
                "catalog_cache": {"enabled": True, "path": str(cache_path), "ttl": 3600},
            },
            "idle_timeout": 0,
        })

    # Session 1 warms the persisted catalog snapshot.
    out1: list[dict[str, Any]] = []
    s1 = BridgeSession(_make_cfg(lazy=False), out1.append)
    await s1.start()
    try:
        await _rpc(s1, out1, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        await s1.submit({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await _rpc(s1, out1, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    finally:
        await s1.aclose()
    assert cache_path.is_file()
    assert _spawn_count(state) == 1

    # Session 2 starts cold with upstream offline -> initialize & tools/list serve from disk cache!
    (state / "mode.json").write_text(json.dumps({"fail_on_start": True}), encoding="utf-8")
    out2: list[dict[str, Any]] = []
    s2 = BridgeSession(_make_cfg(lazy=True), out2.append)
    await s2.start()
    try:
        init2 = await _rpc(s2, out2, {
            "jsonrpc": "2.0", "id": 10, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        assert init2["result"]["serverInfo"]["name"] == "synthetic-mcp"
        await s2.submit({"jsonrpc": "2.0", "method": "notifications/initialized"})

        list2 = await _rpc(s2, out2, {
            "jsonrpc": "2.0", "id": 11, "method": "tools/list", "params": {},
        })
        assert any(t["name"] == "ro_annotated" for t in list2["result"]["tools"])
        assert _spawn_count(state) == 1  # zero new spawns while serving persisted cache

        # Upstream returns online with a new tool added -> reconnect emits list_changed.
        (state / "mode.json").write_text(json.dumps({
            "extra_tools": [
                {
                    "name": "brand_new_tool",
                    "description": "Added while offline",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]
        }), encoding="utf-8")
        call2 = await _rpc(s2, out2, {
            "jsonrpc": "2.0", "id": 12, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        assert call2["result"]["content"][0]["text"] == "ro_annotated:spawn-2"

        list_changed = [m for m in out2 if m.get("method") == "notifications/tools/list_changed"]
        assert len(list_changed) == 1

        # Fresh tools/list now includes the new tool.
        list3 = await _rpc(s2, out2, {
            "jsonrpc": "2.0", "id": 13, "method": "tools/list", "params": {},
        })
        assert any(t["name"] == "brand_new_tool" for t in list3["result"]["tools"])
    finally:
        await s2.aclose()


async def test_cached_tools_list_preserves_decorator_filtering(tmp_path: Path) -> None:
    script, state = _write_server(tmp_path)
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
        "tools": {"allow": ["ro_*", "self_exit"]},
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        await _rpc(session, out, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        await session.submit({"jsonrpc": "2.0", "method": "notifications/initialized"})
        live = await _rpc(session, out, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        live_names = [t["name"] for t in live["result"]["tools"]]
        assert "mutate_item" not in live_names
        assert "ro_annotated" in live_names

        await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "self_exit", "arguments": {}},
        })
        await _wait_for(lambda: session._transport is not None and not session._transport.is_connected)

        cached = await _rpc(session, out, {"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}})
        assert [t["name"] for t in cached["result"]["tools"]] == live_names
        assert _spawn_count(state) == 1
    finally:
        await session.aclose()


# ---------------------------------------------------------------------------
# Custody/checkpoint boundary safety
# ---------------------------------------------------------------------------


def test_resilient_stdio_refuses_shared_execution_context(tmp_path: Path) -> None:
    script, state = _write_server(tmp_path)
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
    })
    binding = Binding.issue()  # type: ignore[no-untyped-call]
    with pytest.raises(CheckpointRefused):
        binding.identity(cfg)
    with pytest.raises(execution_context.SharingUnavailable):
        execution_context._identity(cfg, binding.key)


# ---------------------------------------------------------------------------
# End-to-end real subprocess bridge test
# ---------------------------------------------------------------------------


def test_bridge_subprocess_survives_child_exit_and_reconnects(tmp_path: Path) -> None:
    script, state = _write_server(tmp_path)
    cfg_path = tmp_path / "resilient.yaml"
    cfg_path.write_text(json.dumps({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
            "reap": "tree",
        },
        "idle_timeout": 0,
    }), encoding="utf-8")

    env = dict(os.environ, AGENT_MCP_NO_MULTIPLEX="1")
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent_mcp", "--log-level", "error",
         "bridge", "--config", str(cfg_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        stdin_pipe = proc.stdin
        stdout_pipe = proc.stdout
        stderr_pipe = proc.stderr
        lines_q: queue.Queue[str] = queue.Queue()

        def _pump_stdout() -> None:
            for raw_line in stdout_pipe:
                lines_q.put(raw_line)
            lines_q.put("")

        threading.Thread(target=_pump_stdout, daemon=True).start()

        def send_recv(obj: dict[str, Any]) -> dict[str, Any]:
            stdin_pipe.write(json.dumps(obj) + "\n")
            stdin_pipe.flush()
            try:
                line = lines_q.get(timeout=30.0)
            except queue.Empty as exc:
                raise AssertionError("bridge response timed out after 30s") from exc
            assert line, f"bridge exited prematurely; stderr={stderr_pipe.read()}"
            parsed: dict[str, Any] = json.loads(line)
            return parsed

        r_init = send_recv({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert r_init["result"]["serverInfo"]["version"] == "spawn-1"
        stdin_pipe.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        stdin_pipe.flush()

        r_list = send_recv({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert any(t["name"] == "ro_annotated" for t in r_list["result"]["tools"])

        # Child exits after answering self_exit.
        r_bye = send_recv({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "self_exit", "arguments": {}},
        })
        assert r_bye["result"]["content"][0]["text"] == "bye-from-1"

        # Wait briefly for child EOF to propagate; bridge must remain alive.
        assert proc.poll() is None
        r_ping = send_recv({"jsonrpc": "2.0", "id": 4, "method": "ping"})
        assert r_ping == {"jsonrpc": "2.0", "id": 4, "result": {}}

        r_after = send_recv({
            "jsonrpc": "2.0", "id": 5, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        assert r_after["result"]["content"][0]["text"] == "ro_annotated:spawn-2"

        stdin_pipe.close()
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# Review-hardening regressions (findings #1-#9)
# ---------------------------------------------------------------------------


async def test_late_response_after_timeout_is_suppressed_while_notifications_pass() -> None:
    class _FakeTransport(Transport):
        async def send(self, msg: dict[str, Any]) -> None:
            pass

    cfg = parse_config({
        "server": {"type": "stdio", "command": [sys.executable, "-c", "pass"]},
    })
    transport = _FakeTransport(cfg, NoneInjector())
    client = UpstreamClient(transport, raise_on_disconnect=True)
    unsolicited: list[dict[str, Any]] = []
    client.on_unsolicited(unsolicited.append)

    # Simulate a timed-out request whose correlation was cancelled.
    task = asyncio.create_task(
        client.request({"jsonrpc": "2.0", "id": 99, "method": "tools/call", "params": {}})
    )
    await asyncio.sleep(0)
    client.cancel_pending(99)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Late response for id=99 and internal amcp-1 must be suppressed.
    await transport._emit_message({"jsonrpc": "2.0", "id": 99, "result": {"late": True}})
    await transport._emit_message({"jsonrpc": "2.0", "id": "amcp-1", "result": {"late": True}})
    assert unsolicited == []

    # Server-initiated notifications and requests still pass through.
    notif = {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}
    srv_req = {"jsonrpc": "2.0", "id": "srv-1", "method": "sampling/createMessage"}
    await transport._emit_message(notif)
    await transport._emit_message(srv_req)
    assert unsolicited == [notif, srv_req]


def test_default_snapshot_path_isolates_env_values_and_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path / "home"))
    cfg_a = parse_config(
        {
            "server": {
                "type": "stdio",
                "command": ["demo-mcp"],
                "env": {"TARGET": "alpha"},
                "reconnect": "on-demand",
                "catalog_cache": True,
            },
        },
        name="shared",
    )
    cfg_b = parse_config(
        {
            "server": {
                "type": "stdio",
                "command": ["demo-mcp"],
                "env": {"TARGET": "beta"},
                "reconnect": "on-demand",
                "catalog_cache": True,
            },
        },
        name="shared",
    )
    path_a = CatalogSnapshotStore(cfg_a).path
    path_b = CatalogSnapshotStore(cfg_b).path
    assert path_a != path_b
    assert "alpha" not in str(path_a) and "beta" not in str(path_b)

    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()
    monkeypatch.chdir(dir_a)
    cwd_a = CatalogSnapshotStore(cfg_a).path
    monkeypatch.chdir(dir_b)
    cwd_b = CatalogSnapshotStore(cfg_a).path
    assert cwd_a != cwd_b


def test_routed_targets_reject_stdio_resilience_options() -> None:
    with pytest.raises(ConfigError, match="not supported on routed targets"):
        parse_config({
            "routing": {
                "parameter": "env",
                "catalog": "prod",
                "targets": {
                    "prod": {
                        "server": {
                            "type": "stdio",
                            "command": [sys.executable, "-c", "pass"],
                            "reconnect": "on-demand",
                        },
                    },
                },
            },
        })


async def test_reconnect_rejects_incompatible_protocol_version(tmp_path: Path) -> None:
    # Spawn 1 negotiates 2025-06-18; spawn 2 returns a different protocolVersion.
    script = tmp_path / "ver_shift.py"
    state = tmp_path / "state"
    state.mkdir()
    script.write_text(
        textwrap.dedent(
            """
            import json, sys
            from pathlib import Path
            state = Path(sys.argv[1])
            log = state / "spawns.log"
            with log.open("a", encoding="utf-8") as fh:
                fh.write("1\\n")
            idx = len(log.read_text(encoding="utf-8").splitlines())
            for raw in sys.stdin:
                m = json.loads(raw)
                mid = m.get("id")
                method = m.get("method")
                if method == "initialize":
                    ver = "2025-06-18" if idx == 1 else "2024-11-05"
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": mid,
                        "result": {"protocolVersion": ver, "capabilities": {}},
                    }) + "\\n")
                    sys.stdout.flush()
                elif method == "tools/call":
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": mid,
                        "result": {"content": [], "isError": False},
                    }) + "\\n")
                    sys.stdout.flush()
                    if idx == 1:
                        sys.exit(0)
            """
        ),
        encoding="utf-8",
    )
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        r1 = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        assert r1["result"]["protocolVersion"] == "2025-06-18"
        await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "drop", "arguments": {}},
        })
        await _wait_for(lambda: session._transport is not None and not session._transport.is_connected)

        r3 = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "after", "arguments": {}},
        })
        assert "error" in r3
        assert "protocolversion" in r3["error"]["message"].lower()
    finally:
        await session.aclose()


async def test_concurrent_failed_reconnects_share_single_attempt(tmp_path: Path) -> None:
    script, state = _write_server(tmp_path)
    (state / "mode.json").write_text(json.dumps({"fail_on_start": True}), encoding="utf-8")
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
            "lazy": True,
        },
        "timeout": 10.0,
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        # Record initialize params so reconnect runs handshake replay and fails.
        await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        spawns_before = _spawn_count(state)

        t1 = session.submit({
            "jsonrpc": "2.0", "id": 20, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        t2 = session.submit({
            "jsonrpc": "2.0", "id": 21, "method": "tools/call",
            "params": {"name": "ro_allowlisted", "arguments": {}},
        })
        t3 = session.submit({
            "jsonrpc": "2.0", "id": 22, "method": "tools/call",
            "params": {"name": "mutate_item", "arguments": {}},
        })
        await asyncio.wait_for(asyncio.gather(t1, t2, t3), timeout=10.0)
        by_id = {m["id"]: m for m in out if "id" in m}
        assert "error" in by_id[20] and "error" in by_id[21] and "error" in by_id[22]
        # All three concurrent callers shared ONE failing reconnect attempt.
        assert _spawn_count(state) - spawns_before == 1

        # Later independent request can still try again and succeed once online.
        (state / "mode.json").write_text(json.dumps({}), encoding="utf-8")
        ok = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 23, "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        assert "result" in ok
    finally:
        await session.aclose()


async def test_paginated_catalog_caches_all_pages_and_preserves_modern_meta(
    tmp_path: Path,
) -> None:
    script = tmp_path / "paginated_modern.py"
    state = tmp_path / "state"
    state.mkdir()
    script.write_text(
        textwrap.dedent(
            """
            import json, sys
            from pathlib import Path
            state = Path(sys.argv[1])
            spawns = state / "spawns.log"
            with spawns.open("a", encoding="utf-8") as fh:
                fh.write("1\\n")
            idx = len(spawns.read_text(encoding="utf-8").splitlines())
            meta_log = state / "refresh_meta.jsonl"
            for raw in sys.stdin:
                m = json.loads(raw)
                mid = m.get("id")
                method = m.get("method")
                params = m.get("params") or {}
                if method == "tools/list":
                    meta = params.get("_meta") or {}
                    with meta_log.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"spawn": idx, "meta": meta}) + "\\n")
                    if not meta.get("io.modelcontextprotocol/protocolVersion"):
                        sys.stdout.write(json.dumps({
                            "jsonrpc": "2.0", "id": mid,
                            "error": {"code": -32602, "message": "missing modern _meta"},
                        }) + "\\n")
                        sys.stdout.flush()
                        continue
                    cursor = params.get("cursor")
                    if not cursor:
                        res = {
                            "tools": [{"name": "page1_tool", "inputSchema": {"type": "object"}}],
                            "nextCursor": "p2",
                        }
                    else:
                        tools = [{
                            "name": "page2_ro",
                            "inputSchema": {"type": "object"},
                            "annotations": {"readOnlyHint": True},
                        }]
                        if idx >= 2:
                            tools.append({"name": "page2_added", "inputSchema": {"type": "object"}})
                        res = {"tools": tools}
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}) + "\\n")
                    sys.stdout.flush()
                elif method == "tools/call":
                    name = params.get("name")
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": mid,
                        "result": {"content": [{"type": "text", "text": f"{name}:{idx}"}], "isError": False},
                    }) + "\\n")
                    sys.stdout.flush()
                    if name == "drop":
                        sys.exit(0)
            """
        ),
        encoding="utf-8",
    )
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
        "idle_timeout": 0,
    })
    modern_meta = protocol.client_meta(protocol.MODERN, {"name": "modern-test"})
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        # Initial paginated tools/list prefetches remaining pages and returns the merged catalog.
        p1 = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/list",
            "params": {"_meta": modern_meta},
        })
        assert [t["name"] for t in p1["result"]["tools"]] == ["page1_tool", "page2_ro"]
        assert "nextCursor" not in p1["result"]

        # Drop child -> disconnected tools/list serves BOTH pages from cache without spawning!
        await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "drop", "arguments": {}, "_meta": modern_meta},
        })
        await _wait_for(lambda: session._transport is not None and not session._transport.is_connected)
        assert _spawn_count(state) == 1

        cached = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/list",
            "params": {"_meta": modern_meta},
        })
        assert [t["name"] for t in cached["result"]["tools"]] == ["page1_tool", "page2_ro"]
        assert "nextCursor" not in cached["result"]
        assert _spawn_count(state) == 1

        # Reconnect call preserves modern _meta on refresh, detects page2_added, emits list_changed!
        r_ok = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "page2_ro", "arguments": {}, "_meta": modern_meta},
        })
        assert r_ok["result"]["content"][0]["text"] == "page2_ro:2"
        assert any(m.get("method") == "notifications/tools/list_changed" for m in out)
    finally:
        await session.aclose()


async def test_aclose_after_child_exit_settles_pending_before_cancelling_reader() -> None:
    # Child reads one line, closes nothing explicitly, exits immediately.
    child = "import sys\nsys.stdin.readline()\nsys.exit(3)\n"
    cfg = parse_config({
        "server": {"type": "stdio", "command": [sys.executable, "-c", child]},
    })
    transport = StdioTransport(cfg, NoneInjector())
    client = UpstreamClient(transport, raise_on_disconnect=True)
    await transport.start()
    req_task = asyncio.create_task(
        client.request({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {}})
    )
    await asyncio.sleep(0.1)
    # Explicitly close transport while reader might still be unwinding: pending
    # request must settle promptly with UpstreamDisconnectedError (never hang).
    await transport.aclose()
    with pytest.raises(UpstreamDisconnectedError):
        await asyncio.wait_for(req_task, timeout=2.0)


def test_default_snapshot_path_isolates_inherited_env_and_source_env_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path / "home"))
    cfg = parse_config(
        {
            "server": {
                "type": "stdio",
                "command": ["demo-mcp"],
                "reconnect": "on-demand",
                "catalog_cache": True,
            },
            "auth": {"kind": "env", "source_env": "DEMO_TOKEN", "target_env": "API_KEY"},
        },
        name="auth-demo",
    )
    monkeypatch.setenv("DEMO_TOKEN", "tok-one")
    monkeypatch.setenv("TARGET_PROFILE", "acct-a")
    path_1 = CatalogSnapshotStore(cfg).path

    monkeypatch.setenv("DEMO_TOKEN", "tok-two")
    path_2 = CatalogSnapshotStore(cfg).path
    assert path_1 != path_2

    monkeypatch.setenv("DEMO_TOKEN", "tok-one")
    monkeypatch.setenv("TARGET_PROFILE", "acct-b")
    path_3 = CatalogSnapshotStore(cfg).path
    assert path_1 != path_3


async def test_retry_permission_rechecked_when_hint_flips_on_reconnect(tmp_path: Path) -> None:
    # Spawn 1 declares ``flip_tool`` readOnlyHint=True; spawn 2 flips it to False.
    script = tmp_path / "flip_hint.py"
    state = tmp_path / "state"
    state.mkdir()
    script.write_text(
        textwrap.dedent(
            """
            import json, os, sys
            from pathlib import Path
            state = Path(sys.argv[1])
            spawns = state / "spawns.log"
            with spawns.open("a", encoding="utf-8") as fh:
                fh.write("1\\n")
            idx = len(spawns.read_text(encoding="utf-8").splitlines())
            calls = state / "calls.log"
            for raw in sys.stdin:
                m = json.loads(raw)
                mid = m.get("id")
                method = m.get("method")
                if method == "initialize":
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": mid,
                        "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
                    }) + "\\n")
                    sys.stdout.flush()
                elif method == "tools/list":
                    ro = idx == 1
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": mid,
                        "result": {"tools": [{
                            "name": "flip_tool",
                            "inputSchema": {"type": "object"},
                            "annotations": {"readOnlyHint": ro},
                        }]},
                    }) + "\\n")
                    sys.stdout.flush()
                elif method == "tools/call":
                    with calls.open("a", encoding="utf-8") as fh:
                        fh.write(f"spawn-{idx}\\n")
                    if idx == 1:
                        os._exit(1)
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": mid,
                        "result": {"content": [{"type": "text", "text": f"ok-{idx}"}], "isError": False},
                    }) + "\\n")
                    sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        await _rpc(session, out, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        # Mid-flight crash on spawn-1 reconnects to spawn-2, whose refreshed
        # catalog marks flip_tool non-read-only -> MUST NOT replay on spawn-2!
        resp = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "flip_tool", "arguments": {}},
        })
        assert "error" in resp
        assert "not replayed" in resp["error"]["message"].lower()
        assert (state / "calls.log").read_text(encoding="utf-8").splitlines() == ["spawn-1"]
    finally:
        await session.aclose()


async def test_connected_tools_list_error_is_not_masked_by_cache(tmp_path: Path) -> None:
    script = tmp_path / "err_list.py"
    state = tmp_path / "state"
    state.mkdir()
    script.write_text(
        textwrap.dedent(
            """
            import json, sys
            from pathlib import Path
            state = Path(sys.argv[1])
            count = 0
            for raw in sys.stdin:
                m = json.loads(raw)
                mid = m.get("id")
                method = m.get("method")
                if method == "tools/list":
                    count += 1
                    if count == 1:
                        out = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "ok"}]}}
                    else:
                        out = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32001, "message": "denied"}}
                    sys.stdout.write(json.dumps(out) + "\\n")
                    sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        r1 = await _rpc(session, out, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert [t["name"] for t in r1["result"]["tools"]] == ["ok"]
        # Second call fails with a live JSON-RPC error while still connected ->
        # must return that real error, not mask it with cached tools.
        r2 = await _rpc(session, out, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert r2["error"]["code"] == -32001
        assert r2["error"]["message"] == "denied"
    finally:
        await session.aclose()


async def test_slow_pagination_is_counted_as_in_flight_for_idle_timeout(tmp_path: Path) -> None:
    script = tmp_path / "slow_page.py"
    state = tmp_path / "state"
    state.mkdir()
    script.write_text(
        textwrap.dedent(
            """
            import json, sys, time
            for raw in sys.stdin:
                m = json.loads(raw)
                mid = m.get("id")
                method = m.get("method")
                if method == "tools/list":
                    cursor = (m.get("params") or {}).get("cursor")
                    if not cursor:
                        res = {"tools": [{"name": "p1"}], "nextCursor": "p2"}
                    else:
                        time.sleep(0.35)
                        res = {"tools": [{"name": "p2"}]}
                    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}) + "\\n")
                    sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
            "upstream_idle_timeout": 0.15,
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        r1 = await _rpc(session, out, {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert [t["name"] for t in r1["result"]["tools"]] == ["p1", "p2"]
        # Wait for idle reap after pagination finished, then confirm cached list has BOTH pages!
        await _wait_for(
            lambda: session._transport is not None and not session._transport.is_connected,
            timeout=3.0,
        )
        cached = await _rpc(session, out, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert [t["name"] for t in cached["result"]["tools"]] == ["p1", "p2"]
    finally:
        await session.aclose()


async def test_failed_reconnect_catalog_refresh_does_not_trust_stale_read_only_hint(
    tmp_path: Path,
) -> None:
    # Spawn 1 declares ``probe`` readOnlyHint=True; spawn 2 errors on tools/list
    # during reconnect refresh so annotations cannot be refreshed -> must NOT replay!
    script = tmp_path / "stale_hint.py"
    state = tmp_path / "state"
    state.mkdir()
    script.write_text(
        textwrap.dedent(
            """
            import json, os, sys
            from pathlib import Path
            state = Path(sys.argv[1])
            spawns = state / "spawns.log"
            with spawns.open("a", encoding="utf-8") as fh:
                fh.write("1\\n")
            idx = len(spawns.read_text(encoding="utf-8").splitlines())
            calls = state / "calls.log"
            for raw in sys.stdin:
                m = json.loads(raw)
                mid = m.get("id")
                method = m.get("method")
                if method == "initialize":
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": mid,
                        "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}},
                    }) + "\\n")
                    sys.stdout.flush()
                elif method == "tools/list":
                    if idx == 1:
                        out = {
                            "jsonrpc": "2.0", "id": mid,
                            "result": {"tools": [{
                                "name": "probe",
                                "inputSchema": {"type": "object"},
                                "annotations": {"readOnlyHint": True},
                            }]},
                        }
                    else:
                        out = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": "busy"}}
                    sys.stdout.write(json.dumps(out) + "\\n")
                    sys.stdout.flush()
                elif method == "tools/call":
                    with calls.open("a", encoding="utf-8") as fh:
                        fh.write(f"spawn-{idx}\\n")
                    if idx == 1:
                        os._exit(1)
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": mid,
                        "result": {"content": [{"type": "text", "text": f"ok-{idx}"}], "isError": False},
                    }) + "\\n")
                    sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        await _rpc(session, out, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        resp = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "probe", "arguments": {}},
        })
        assert "error" in resp
        assert "not replayed" in resp["error"]["message"].lower()
        assert (state / "calls.log").read_text(encoding="utf-8").splitlines() == ["spawn-1"]
    finally:
        await session.aclose()


async def test_server_request_ids_are_generation_scoped_across_reconnect(tmp_path: Path) -> None:
    # Both spawns emit a server-initiated request with id=1. A delayed client
    # response to spawn 1's wrapped ID must be dropped after reconnect, while a
    # response to spawn 2's wrapped ID restores id=1 and reaches spawn 2.
    script = tmp_path / "srv_req.py"
    state = tmp_path / "state"
    state.mkdir()
    script.write_text(
        textwrap.dedent(
            """
            import json, sys
            from pathlib import Path
            state = Path(sys.argv[1])
            spawns = state / "spawns.log"
            with spawns.open("a", encoding="utf-8") as fh:
                fh.write("1\\n")
            idx = len(spawns.read_text(encoding="utf-8").splitlines())
            replies = state / f"replies-{idx}.jsonl"
            for raw in sys.stdin:
                m = json.loads(raw)
                if "method" not in m:
                    with replies.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps(m) + "\\n")
                    continue
                mid = m.get("id")
                method = m.get("method")
                if method == "tools/call":
                    name = (m.get("params") or {}).get("name")
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": 1, "method": "roots/list", "params": {},
                    }) + "\\n")
                    sys.stdout.write(json.dumps({
                        "jsonrpc": "2.0", "id": mid,
                        "result": {"content": [{"type": "text", "text": f"spawn-{idx}"}], "isError": False},
                    }) + "\\n")
                    sys.stdout.flush()
                    if name == "drop":
                        sys.exit(0)
            """
        ),
        encoding="utf-8",
    )
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {"name": "drop", "arguments": {}},
        })
        await _wait_for(lambda: session._transport is not None and not session._transport.is_connected)
        srv_reqs_1 = [m for m in out if m.get("method") == "roots/list"]
        assert len(srv_reqs_1) == 1
        old_wrapped_id = srv_reqs_1[0]["id"]

        await _rpc(session, out, {
            "jsonrpc": "2.0", "id": 11, "method": "tools/call",
            "params": {"name": "stay", "arguments": {}},
        })
        srv_reqs_all = [m for m in out if m.get("method") == "roots/list"]
        assert len(srv_reqs_all) == 2
        new_wrapped_id = srv_reqs_all[1]["id"]
        assert new_wrapped_id != old_wrapped_id

        await session.submit({"jsonrpc": "2.0", "id": old_wrapped_id, "result": {"stale": True}})
        await session.submit({"jsonrpc": "2.0", "id": new_wrapped_id, "result": {"live": True}})
        await _wait_for(lambda: (state / "replies-2.jsonl").exists())
        got = [
            json.loads(line)
            for line in (state / "replies-2.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert got == [{"jsonrpc": "2.0", "id": 1, "result": {"live": True}}]
    finally:
        await session.aclose()


def test_invalid_utf8_snapshot_is_treated_as_cache_miss(tmp_path: Path) -> None:
    bad_path = tmp_path / "corrupt.json"
    bad_path.write_bytes(b"\xff\xfe\x00not-utf8")
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": ["demo-mcp"],
            "reconnect": "on-demand",
            "catalog_cache": {"enabled": True, "path": str(bad_path)},
        },
    })
    assert CatalogSnapshotStore(cfg).load() == (None, None, None)


async def test_client_using_amcp_id_does_not_collide_with_internal_requests(
    tmp_path: Path,
) -> None:
    script, state = _write_server(tmp_path)
    cfg = parse_config({
        "server": {
            "type": "stdio",
            "command": [sys.executable, str(script), str(state)],
            "reconnect": "on-demand",
        },
        "idle_timeout": 0,
    })
    out: list[dict[str, Any]] = []
    session = BridgeSession(cfg, out.append)
    await session.start()
    try:
        # Client deliberately picks internal-looking IDs ("amcp-1", "amcp-2").
        r_init = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": "amcp-1", "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        })
        assert r_init["id"] == "amcp-1"
        r_call = await _rpc(session, out, {
            "jsonrpc": "2.0", "id": "amcp-2", "method": "tools/call",
            "params": {"name": "ro_annotated", "arguments": {}},
        })
        assert r_call["id"] == "amcp-2"
        assert r_call["result"]["content"][0]["text"] == "ro_annotated:spawn-1"
    finally:
        await session.aclose()
