from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_mcp.auth import base as auth_base
from agent_mcp.client import OneShotSession, UpstreamError
from agent_mcp.config import BridgeConfig, parse_config
from agent_mcp.ipc import list_tools_via_socket
from agent_mcp.serve import (
    _HAS_AF_UNIX,
    Server,
    WarmPool,
    _read_endpoint,
    call_via_socket,
    request_via_socket,
    serve_socket_if_available,
)
from agent_mcp.session import BridgeSession

# The serve daemon is cross-platform: an AF_UNIX socket on POSIX, a loopback-TCP
# listener + token on Windows (where asyncio has no AF_UNIX). Every test drives
# it through the transport-agnostic helpers (``serve_socket_if_available``,
# ``request_via_socket``, ``call_via_socket``), so the suite runs on both. The
# token-enforcement test is loopback-TCP specific (no token on AF_UNIX).
tcp_transport_only = pytest.mark.skipif(
    _HAS_AF_UNIX, reason="loopback-TCP transport only (no AF_UNIX, e.g. Windows)")

# A minimal stdio MCP child: answers initialize, tools/list, and tools/call.
# tools/call echoes its arguments back as text so we can assert round-trips.
_CHILD = (
    "import sys,json\n"
    "for line in sys.stdin:\n"
    "    line=line.strip()\n"
    "    if not line: continue\n"
    "    m=json.loads(line)\n"
    "    mid=m.get('id'); method=m.get('method')\n"
    "    if mid is None: continue\n"
    "    if method=='initialize':\n"
    "        r={'protocolVersion':'2025-06-18','capabilities':{},"
    "'serverInfo':{'name':'echo'}}\n"
    "    elif method=='tools/list':\n"
    "        r={'tools':[{'name':'echo','description':'d','inputSchema':{'type':'object'}}]}\n"
    "    elif method=='tools/call':\n"
    "        a=m.get('params',{}).get('arguments',{})\n"
    "        r={'content':[{'type':'text','text':json.dumps(a)}]}\n"
    "    else:\n"
    "        r={}\n"
    "    sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':r})+'\\n')\n"
    "    sys.stdout.flush()\n"
)


def _cfg(extra: dict[str, Any] | None = None) -> BridgeConfig:
    data: dict[str, Any] = {
        "server": {"type": "stdio", "command": [sys.executable, "-c", _CHILD]},
        "auth": {"kind": "none"},
    }
    if extra:
        data.update(extra)
    return parse_config(data)


async def test_warmpool_reuses_one_session() -> None:
    pool = WarmPool()
    cfg = _cfg()
    try:
        r1 = await pool.call("k", cfg, "echo", {"n": 1})
        assert pool.size == 1
        # Same session object is reused across calls (no reopen).
        entry = pool._entries["k"]
        sess1 = entry.session
        r2 = await pool.call("k", cfg, "echo", {"n": 2})
        assert pool._entries["k"].session is sess1
        assert pool.size == 1
        assert json.loads(r1["content"][0]["text"]) == {"n": 1}
        assert json.loads(r2["content"][0]["text"]) == {"n": 2}
    finally:
        await pool.close_all()
    assert pool.size == 0


async def test_warmpool_cli_bridge_recovers_from_transient_auth_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient CLI-bridge auth failure must not permanently poison the
    warm-pooled session.

    Regression test: ``CliTransport`` used to compute its spawn environment
    (including the auth-injected token) once and cache it for the life of the
    transport object. ``WarmPool`` keeps that same transport alive across
    many calls over hours (exactly this test's ``pool.call`` reuse), so a
    one-time hiccup in the auth command (e.g. a cold vault) permanently broke
    every subsequent call for that bridge until the daemon restarted. The
    auth command here fails on its first invocation and succeeds afterward.
    Within the injector's brief negative-cache window the failing source is
    not re-run; once that window elapses, the next ``pool.call`` against the
    same warm session must receive the token, not the poisoned/ambient
    environment from the first failure.
    """
    # Hermetic: the first call's assertion depends on MY_TOKEN being absent
    # from the base environment CliTransport merges in.
    monkeypatch.delenv("MY_TOKEN", raising=False)
    counter = tmp_path / "invocations"
    auth_script = tmp_path / "mint_token.py"
    auth_script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        f"counter = Path({str(counter)!r})\n"
        "n = int(counter.read_text()) + 1 if counter.exists() else 1\n"
        "counter.write_text(str(n))\n"
        "if n == 1:\n"
        "    sys.exit(1)\n"
        "print('sekret-456')\n",
        encoding="utf-8",
    )
    tool_md = tmp_path / "whoami.md"
    mcp = {
        "name": "whoami",
        "description": "echo the injected token",
        "inputSchema": {"type": "object", "properties": {}},
        "invoke": {
            "command": sys.executable,
            "args": ["-c", "import os,sys; "
                     "sys.stdout.write(os.environ.get('MY_TOKEN', '<unset>'))"],
        },
    }
    tool_md.write_text("---\n" + json.dumps({"mcp": mcp}) + "\n---\n", encoding="utf-8")
    cfg = _cfg({
        "server": {"type": "cli", "tools_from": [str(tool_md)]},
        "auth": {"kind": "command", "command": [sys.executable, str(auth_script)],
                 "parse": "raw", "target_env": "MY_TOKEN"},
    })

    pool = WarmPool()
    try:
        r1 = await pool.call("k", cfg, "whoami", {})
        assert pool.size == 1
        entry = pool._entries["k"]
        sess1 = entry.session
        assert r1["content"][0]["text"] == "<unset>"

        # Inside the negative-cache window the failing source is not re-run.
        r_cached = await pool.call("k", cfg, "whoami", {})
        assert r_cached["content"][0]["text"] == "<unset>"
        assert counter.read_text() == "1"

        monkeypatch.setattr(auth_base, "NEGATIVE_CACHE_SECONDS", 0.0)
        r2 = await pool.call("k", cfg, "whoami", {})
        # Same warm session/transport reused, not reopened.
        assert pool._entries["k"].session is sess1
        assert pool.size == 1
        assert r2["content"][0]["text"] == "sekret-456"
    finally:
        await pool.close_all()


async def test_warmpool_list() -> None:
    pool = WarmPool()
    try:
        tools = await pool.list("k", _cfg())
        assert [t["name"] for t in tools] == ["echo"]
    finally:
        await pool.close_all()


async def test_closed_pool_rejects_new_work_without_opening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unexpected_open(session: OneShotSession) -> OneShotSession:
        pytest.fail("closed pool must not open an upstream")

    monkeypatch.setattr(OneShotSession, "__aenter__", unexpected_open)
    pool = WarmPool()
    await pool.close_all()
    with pytest.raises(UpstreamError, match="warm pool is closing"):
        await pool.list("new", _cfg())
    with pytest.raises(UpstreamError, match="warm pool is closing"):
        await pool.call("new", _cfg(), "echo", {})
    assert pool.size == 0


async def test_warmpool_enforces_fresh_tool_filter() -> None:
    pool = WarmPool()
    try:
        initial = _cfg()
        await pool.call("k", initial, "echo", {"value": 1})
        session = pool._entries["k"].session

        denied = _cfg({"tools": {"deny": ["echo"]}})
        with pytest.raises(UpstreamError, match="blocked by bridge tools filter"):
            await pool.call("k", denied, "echo", {})
        assert await pool.list("k", denied) == []
        assert pool._entries["k"].session is not session
    finally:
        await pool.close_all()


async def test_warmpool_reopens_when_config_widens() -> None:
    pool = WarmPool()
    try:
        denied = _cfg({"tools": {"deny": ["echo"]}})
        assert await pool.list("k", denied) == []
        old_session = pool._entries["k"].session

        widened = _cfg()
        assert [tool["name"] for tool in await pool.list("k", widened)] == ["echo"]
        assert pool._entries["k"].session is not old_session
        result = await pool.call("k", widened, "echo", {"value": 2})
        assert json.loads(result["content"][0]["text"]) == {"value": 2}
    finally:
        await pool.close_all()


async def test_busy_bridge_does_not_block_other_bridge() -> None:
    pool = WarmPool()
    lock = await pool._key_lock("busy")
    await lock.acquire()
    queued = asyncio.create_task(pool.call("busy", _cfg(), "echo", {"value": 1}))
    try:
        result = await asyncio.wait_for(
            pool.call("other", _cfg(), "echo", {"value": 2}),
            timeout=2,
        )
        assert json.loads(result["content"][0]["text"]) == {"value": 2}
    finally:
        lock.release()
        await queued
        await pool.close_all()


async def test_server_roundtrip_over_socket(tmp_path: Path) -> None:
    sock = tmp_path / "serve.sock"
    # Write a bridge config to a file so the server can load_config(bridge).
    bridge = tmp_path / "echo.mcp.yaml"
    bridge.write_text(
        "server:\n  type: stdio\n  command:\n"
        f"    - {sys.executable}\n    - '-c'\n    - |\n"
        + "".join("      " + ln + "\n" for ln in _CHILD.splitlines())
        + "auth:\n  kind: none\n",
        encoding="utf-8",
    )
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        # Wait for the daemon handle to appear.
        for _ in range(50):
            if serve_socket_if_available(str(sock)):
                break
            await asyncio.sleep(0.05)
        assert serve_socket_if_available(str(sock)) == sock

        # ping
        pong = await _request(sock, {"op": "ping"})
        assert pong["ok"] and pong["pong"]

        # call via helper
        resp = await call_via_socket(sock, str(bridge), "echo", {"hello": "world"})
        assert resp["ok"]
        assert json.loads(resp["content"]) == {"hello": "world"}
        assert resp["isError"] is False
    finally:
        # shutdown op stops the server
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)
    # handle cleaned up on shutdown (socket file on POSIX / endpoint on Windows)
    assert serve_socket_if_available(str(sock)) is None


async def test_server_list_op_over_socket_matches_cold_materialize_filtering(
    tmp_path: Path,
) -> None:
    """The wire-protocol counterpart of materialize's daemon fast path: a
    caller sends ``{"op": "list"}`` and gets exactly the same (bridge
    ``tools:``-filtered) result the cold ``OneShotSession.list_tools()`` path
    already returns -- consulting a warm daemon must not change *what*
    materialize projects, only *how fast* it gets there."""
    sock = tmp_path / "serve.sock"
    bridge = tmp_path / "echo.mcp.yaml"
    bridge.write_text(
        "server:\n  type: stdio\n  command:\n"
        f"    - {sys.executable}\n    - '-c'\n    - |\n"
        + "".join("      " + ln + "\n" for ln in _CHILD.splitlines())
        + "auth:\n  kind: none\ntools:\n  deny: ['echo']\n",
        encoding="utf-8",
    )
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        for _ in range(50):
            if serve_socket_if_available(str(sock)):
                break
            await asyncio.sleep(0.05)
        assert serve_socket_if_available(str(sock)) == sock

        resp = await list_tools_via_socket(sock, str(bridge))
        assert resp["ok"]
        # The bridge's tools.deny filter is honored, same as a cold
        # OneShotSession.list_tools() call against this same config would do.
        assert resp["tools"] == []
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)


async def test_server_reports_config_error(tmp_path: Path) -> None:
    sock = tmp_path / "serve.sock"
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        for _ in range(50):
            if serve_socket_if_available(str(sock)):
                break
            await asyncio.sleep(0.05)
        resp = await call_via_socket(sock, str(tmp_path / "nope.yaml"), "echo", {})
        assert resp["ok"] is False
        assert "config" in resp["error"]
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)


def test_socket_detection_negatives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MCP_NO_SERVE", raising=False)
    # Missing path -> None
    assert serve_socket_if_available(str(tmp_path / "absent.sock")) is None
    # A regular file (not a socket) -> None
    reg = tmp_path / "regular"
    reg.write_text("x", encoding="utf-8")
    assert serve_socket_if_available(str(reg)) is None
    # AGENT_MCP_NO_SERVE forces None even if a socket exists
    monkeypatch.setenv("AGENT_MCP_NO_SERVE", "1")
    assert serve_socket_if_available(str(reg)) is None


def _bridge_file(tmp_path: Path) -> Path:
    bridge = tmp_path / "echo.mcp.yaml"
    bridge.write_text(
        "server:\n  type: stdio\n  command:\n"
        f"    - {sys.executable}\n    - '-c'\n    - |\n"
        + "".join("      " + ln + "\n" for ln in _CHILD.splitlines())
        + "auth:\n  kind: none\n",
        encoding="utf-8",
    )
    return bridge


def test_call_verb_uses_serve_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The `call` verb routes through a running daemon (fast-path integration)."""
    import threading

    from agent_mcp.__main__ import main

    sock = tmp_path / "current" / "serve.sock"
    bridge = _bridge_file(tmp_path)

    server = Server(sock)
    ready = threading.Event()

    def _run() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _serve() -> None:
            starter = asyncio.create_task(server.serve_forever())
            for _ in range(100):
                if sock.exists():
                    break
                await asyncio.sleep(0.02)
            ready.set()
            await starter

        loop.run_until_complete(_serve())
        loop.close()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    assert ready.wait(timeout=5)

    monkeypatch.setenv("AGENT_MCP_SERVE_SOCKET", str(sock))
    monkeypatch.delenv("AGENT_MCP_NO_SERVE", raising=False)
    try:
        rc = main(["call", str(bridge), "echo", '{"served": true}'])
        assert rc == 0
        out = capsys.readouterr().out
        assert json.loads(out.strip()) == {"served": True}
        assert server.pool.size == 1  # the daemon held a warm session
    finally:
        loop2 = asyncio.new_event_loop()

        async def _shutdown() -> None:
            await request_via_socket(sock, {"op": "shutdown"})

        loop2.run_until_complete(_shutdown())
        loop2.close()
        thread.join(timeout=5)


@tcp_transport_only
async def test_tcp_endpoint_published_and_token_enforced(tmp_path: Path) -> None:
    """On the loopback-TCP transport the endpoint sidecar carries port+token, an
    unauthenticated connection is rejected, and the token grants access."""
    sock = tmp_path / "serve.sock"
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        for _ in range(50):
            if serve_socket_if_available(str(sock)):
                break
            await asyncio.sleep(0.05)
        ep = _read_endpoint(sock)
        assert ep is not None
        assert isinstance(ep["port"], int) and ep["port"] > 0
        assert ep["token"]

        # A raw connection that omits the token is rejected as unauthorized.
        reader, writer = await asyncio.open_connection("127.0.0.1", ep["port"])
        writer.write(b'{"op":"ping"}\n')
        await writer.drain()
        resp = json.loads(await reader.readline())
        assert resp["ok"] is False and "unauthorized" in resp["error"]
        writer.close()

        # request_via_socket presents the token -> authorized.
        pong = await _request(sock, {"op": "ping"})
        assert pong["ok"] and pong["pong"]
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)
    # Endpoint sidecar cleaned up on shutdown.
    assert serve_socket_if_available(str(sock)) is None
    assert _read_endpoint(sock) is None



# -- full-session attach (the #744 multiplexer session-host) ------------------

def _write_bridge_config(tmp_path: Path, name: str = "echo.mcp.yaml") -> Path:
    """Write a stdio-echo bridge config file the server can load_config()."""
    bridge = tmp_path / name
    bridge.write_text(
        "server:\n  type: stdio\n  command:\n"
        f"    - {sys.executable}\n    - '-c'\n    - |\n"
        + "".join("      " + ln + "\n" for ln in _CHILD.splitlines())
        + "auth:\n  kind: none\n",
        encoding="utf-8",
    )
    return bridge


async def _await_socket(sock: Path) -> None:
    for _ in range(50):
        if serve_socket_if_available(str(sock)):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("serve socket never appeared")


async def _rpc(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, msg: dict[str, Any],
) -> dict[str, Any]:
    writer.write((json.dumps(msg) + "\n").encode())
    await writer.drain()
    line = await asyncio.wait_for(reader.readline(), timeout=10)
    reply: dict[str, Any] = json.loads(line)
    return reply


async def _request(sock: Path, msg: dict[str, Any]) -> dict[str, Any]:
    resp = await request_via_socket(sock, msg)
    assert resp is not None
    return resp


async def test_attach_full_session_roundtrip(tmp_path: Path) -> None:
    from agent_mcp.serve import open_attached_session

    sock = tmp_path / "serve.sock"
    bridge = _write_bridge_config(tmp_path)
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        await _await_socket(sock)
        reader, writer = await open_attached_session(sock, str(bridge))
        init = await _rpc(reader, writer,
                          {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {}})
        assert init["id"] == 1 and "result" in init
        tl = await _rpc(reader, writer,
                        {"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                         "params": {}})
        assert [t["name"] for t in tl["result"]["tools"]] == ["echo"]
        call = await _rpc(reader, writer,
                          {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": "echo", "arguments": {"k": "v"}}})
        assert json.loads(call["result"]["content"][0]["text"]) == {"k": "v"}
        writer.close()
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)


async def test_forced_drain_preserves_real_attached_mcp_session(tmp_path: Path) -> None:
    from agent_mcp import cutover
    from agent_mcp.serve import open_attached_session

    sock = tmp_path / "serve.sock"
    bridge = _write_bridge_config(tmp_path)
    server = Server(sock, enable_lease=False, control_port=0, control_token="tok")
    task = asyncio.create_task(server.serve_forever())
    writer = None
    try:
        await _await_socket(sock)
        reader, writer = await open_attached_session(sock, str(bridge))
        initialized = await _rpc(
            reader, writer,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert initialized["id"] == 1 and "result" in initialized
        assert server.attached == 1
        assert isinstance(server._control_server, asyncio.Server)
        port = server._control_server.sockets[0].getsockname()[1]
        context = cutover._CutoverContext(
            data_root=tmp_path, new_socket_path=tmp_path / "new.sock",
            new_log_path=tmp_path / "new.log", new_control_token="tok",
            old_control_token=None, token_by_port={port: "tok"},
        )
        client = cutover.CutoverClient(f"http://127.0.0.1:{port}", context)
        result = await asyncio.to_thread(client.drain, timeout=0, poll=0, force=True)
        assert result["drained"] is False and result["forced"] is False
        assert result["busy_sessions"] == 1
        reply = await _rpc(
            reader, writer,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "echo", "arguments": {"still": "attached"}}},
        )
        assert json.loads(reply["result"]["content"][0]["text"]) == {"still": "attached"}
        assert server.attached == 1 and not task.done()
    finally:
        if writer is not None:
            writer.close()
            await writer.wait_closed()
        server._stop.set()
        await asyncio.wait_for(task, timeout=5)


async def test_two_attached_sessions_are_independent(tmp_path: Path) -> None:
    # One serve process hosts two concurrent client sessions, each with its own
    # upstream + pipeline (the multiplexer property: interpreters collapse, but
    # per-client MCP sessions stay separate).
    from agent_mcp.serve import open_attached_session

    sock = tmp_path / "serve.sock"
    bridge = _write_bridge_config(tmp_path)
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        await _await_socket(sock)
        r1, w1 = await open_attached_session(sock, str(bridge))
        r2, w2 = await open_attached_session(sock, str(bridge))
        # Interleave calls; each session echoes its own arguments back.
        a = await _rpc(r1, w1, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "echo", "arguments": {"s": "one"}}})
        b = await _rpc(r2, w2, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": "echo", "arguments": {"s": "two"}}})
        assert json.loads(a["result"]["content"][0]["text"]) == {"s": "one"}
        assert json.loads(b["result"]["content"][0]["text"]) == {"s": "two"}
        assert server.pool.size == 0  # attach sessions bypass the WarmPool
        w1.close()
        w2.close()
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)


async def test_attach_missing_bridge_is_refused(tmp_path: Path) -> None:
    from agent_mcp.serve import open_attached_session

    sock = tmp_path / "serve.sock"
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        await _await_socket(sock)
        with pytest.raises(OSError):
            await open_attached_session(sock, str(tmp_path / "does-not-exist.yaml"))
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)


async def test_attached_session_survives_invalid_json(tmp_path: Path) -> None:
    # A garbage line after attach is logged and dropped; the session stays live
    # and still answers the next valid request.
    from agent_mcp.serve import open_attached_session

    sock = tmp_path / "serve.sock"
    bridge = _write_bridge_config(tmp_path)
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        await _await_socket(sock)
        reader, writer = await open_attached_session(sock, str(bridge))
        writer.write(b"not json at all\n")
        await writer.drain()
        call = await _rpc(reader, writer,
                          {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "echo", "arguments": {"ok": 1}}})
        assert json.loads(call["result"]["content"][0]["text"]) == {"ok": 1}
        writer.close()
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)


# -- host lifecycle: single-instance lease + attach refcount + idle-evict (#744) --

async def test_second_host_stands_down_under_lease(tmp_path: Path) -> None:
    """A second host on the same home (lock dir) can't take the single-instance
    lease, so it stands down without binding -- the first host keeps the socket."""
    sock = tmp_path / "serve.sock"
    server_a = Server(sock)
    task_a = asyncio.create_task(server_a.serve_forever())
    try:
        await _await_socket(sock)
        # A second host pointed at the same home stands down immediately: its
        # serve_forever returns without ever binding (it never took the lease).
        server_b = Server(sock)
        await asyncio.wait_for(server_b.serve_forever(), timeout=5)
        assert server_b._server is None  # never bound
        # The first host is still live and answering.
        pong = await _request(sock, {"op": "ping"})
        assert pong["ok"] and pong["pong"]
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task_a, timeout=5)


async def test_host_idle_evicts_with_no_attached_sessions(tmp_path: Path) -> None:
    """With nothing attached and no activity, the host self-evicts after its idle
    window -- serve_forever returns on its own (the losable/refcounted property)."""
    sock = tmp_path / "serve.sock"
    server = Server(sock, idle_timeout=0.2)
    # serve_forever should return by itself (idle self-eviction), no shutdown op.
    await asyncio.wait_for(server.serve_forever(), timeout=5)
    # Handle cleaned up on the self-eviction path.
    assert serve_socket_if_available(str(sock)) is None


async def test_attach_refcount_keeps_host_alive_then_evicts(tmp_path: Path) -> None:
    """An attached session holds the host open past the idle window; once it
    detaches and the window elapses, the host evicts itself."""
    from agent_mcp.serve import open_attached_session

    sock = tmp_path / "serve.sock"
    bridge = _write_bridge_config(tmp_path)
    server = Server(sock, idle_timeout=0.3)
    task = asyncio.create_task(server.serve_forever())
    await _await_socket(sock)
    _reader, writer = await open_attached_session(sock, str(bridge))
    # ping reports the live attach count.
    pong = await _request(sock, {"op": "ping"})
    assert pong["attached"] == 1
    # Hold well past the idle window; the attached session keeps the host alive.
    await asyncio.sleep(0.6)
    assert not task.done()
    # Detach; now the host should evict itself after the idle window elapses.
    writer.close()
    await asyncio.wait_for(task, timeout=5)
    assert serve_socket_if_available(str(sock)) is None


async def test_pending_attach_reserves_host_before_upstream_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Admission holds liveness even when opening the upstream exceeds idle time."""
    import time

    from agent_mcp.serve import open_attached_session

    entered, release = asyncio.Event(), asyncio.Event()
    original_start = BridgeSession.start

    async def slow_start(session: BridgeSession) -> None:
        entered.set()
        await release.wait()
        await original_start(session)

    monkeypatch.setattr(BridgeSession, "start", slow_start)
    sock = tmp_path / "serve.sock"
    bridge = _write_bridge_config(tmp_path)
    server = Server(sock, idle_timeout=0.3)
    task = asyncio.create_task(server.serve_forever())
    attach = None
    writer = None
    try:
        await _await_socket(sock)
        attach = asyncio.create_task(open_attached_session(sock, str(bridge)))
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert server.attached == 1
        server._last_active = time.monotonic() - 10
        server._maybe_idle_evict()
        assert not server._stop.is_set()
        release.set()
        _reader, writer = await asyncio.wait_for(attach, timeout=5)
        assert (await _request(sock, {"op": "ping"}))["attached"] == 1
    finally:
        release.set()
        if attach is not None and writer is None:
            with contextlib.suppress(Exception):
                _reader, writer = await asyncio.wait_for(attach, timeout=5)
        if writer is not None:
            writer.close()
        if not task.done():
            await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.parametrize("operation", ["call", "list"])
async def test_shutdown_drains_pending_warm_open_before_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    original_open = OneShotSession.__aenter__
    closed: list[OneShotSession] = []
    original_close = OneShotSession.__aexit__

    async def slow_open(session: OneShotSession) -> OneShotSession:
        entered.set()
        await release.wait()
        return await original_open(session)

    async def record_close(session: OneShotSession, *args: object) -> None:
        await original_close(session, *args)
        closed.append(session)

    monkeypatch.setattr(OneShotSession, "__aenter__", slow_open)
    monkeypatch.setattr(OneShotSession, "__aexit__", record_close)
    sock = tmp_path / "serve.sock"
    bridge = _write_bridge_config(tmp_path)
    server = Server(sock, idle_timeout=0, enable_lease=False)
    retired = asyncio.Event()
    monkeypatch.setattr(server, "_release_lease", retired.set)
    host = asyncio.create_task(server.serve_forever())
    request = None
    try:
        await _await_socket(sock)
        request = asyncio.create_task(request_via_socket(sock, {
            "op": operation, "bridge": str(bridge), "tool": "echo", "arguments": {},
        }))
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert server.pool.size == 1
        assert (await _request(sock, {"op": "shutdown"}))["ok"]
        await asyncio.sleep(0)
        assert not host.done() and not retired.is_set()
        release.set()
        response = await asyncio.wait_for(request, timeout=5)
        assert response is not None and response["ok"]
        await asyncio.wait_for(host, timeout=5)
        assert retired.is_set() and len(closed) == 1 and server.pool.size == 0
    finally:
        release.set()
        server.stop()
        if request is not None:
            await asyncio.gather(request, return_exceptions=True)
        await asyncio.wait_for(host, timeout=5)


async def test_failed_attach_releases_reservation_and_closes_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_mcp.serve import open_attached_session

    closed: list[BridgeSession] = []

    async def failed_start(session: BridgeSession) -> None:
        raise RuntimeError("fixture connect failure")

    async def record_close(session: BridgeSession) -> None:
        closed.append(session)

    monkeypatch.setattr(BridgeSession, "start", failed_start)
    monkeypatch.setattr(BridgeSession, "aclose", record_close)
    sock = tmp_path / "serve.sock"
    bridge = _write_bridge_config(tmp_path)
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        await _await_socket(sock)
        with pytest.raises(OSError, match="fixture connect failure"):
            await open_attached_session(sock, str(bridge))
        assert (await _request(sock, {"op": "ping"}))["attached"] == 0
        assert len(closed) == 1
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)


async def test_disabling_lease_allows_two_hosts(tmp_path: Path) -> None:
    """enable_lease=False lets a test run two hosts on one home (the lease is the
    only thing preventing it) -- a guard that the stand-down above is lease-driven."""
    sock_a = tmp_path / "a.sock"
    sock_b = tmp_path / "b.sock"
    a = Server(sock_a, enable_lease=False)
    b = Server(sock_b, enable_lease=False, lease_service="agent-mcp-serve")
    ta = asyncio.create_task(a.serve_forever())
    tb = asyncio.create_task(b.serve_forever())
    try:
        await _await_socket(sock_a)
        await _await_socket(sock_b)
        assert (await _request(sock_a, {"op": "ping"}))["ok"]
        assert (await _request(sock_b, {"op": "ping"}))["ok"]
    finally:
        await request_via_socket(sock_a, {"op": "shutdown"})
        await request_via_socket(sock_b, {"op": "shutdown"})
        await asyncio.wait_for(ta, timeout=5)
        await asyncio.wait_for(tb, timeout=5)


async def test_detach_decrements_refcount_even_if_aclose_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A teardown error on detach must not wedge the refcount: _attached still
    returns to 0, so idle-eviction is never blocked by a failed aclose."""
    from agent_mcp.serve import open_attached_session

    orig_aclose = BridgeSession.aclose

    async def _boom(self: BridgeSession) -> None:
        await orig_aclose(self)
        raise RuntimeError("teardown blew up")

    monkeypatch.setattr(BridgeSession, "aclose", _boom)

    sock = tmp_path / "serve.sock"
    bridge = _write_bridge_config(tmp_path)
    server = Server(sock, idle_timeout=0.3)
    task = asyncio.create_task(server.serve_forever())
    try:
        await _await_socket(sock)
        _reader, writer = await open_attached_session(sock, str(bridge))
        assert (await _request(sock, {"op": "ping"}))["attached"] == 1
        writer.close()
        # The failing aclose still drops the refcount; the host then idle-evicts.
        await asyncio.wait_for(task, timeout=5)
        assert server.attached == 0
    finally:
        if not task.done():
            await request_via_socket(sock, {"op": "shutdown"})
            await asyncio.wait_for(task, timeout=5)


@pytest.mark.parametrize("completion", ["normal", "error", "cancel"])
async def test_attach_reservation_covers_request_drain_and_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, completion: str,
) -> None:
    import time

    from agent_mcp.serve import open_attached_session

    request_entered, request_release = asyncio.Event(), asyncio.Event()
    close_entered, teardown_entered, teardown_release = (
        asyncio.Event(), asyncio.Event(), asyncio.Event())
    handlers: list[asyncio.Task[Any]] = []
    original_start = BridgeSession.start
    original_dispatch = BridgeSession._dispatch
    original_close = BridgeSession.aclose

    async def record_start(session: BridgeSession) -> None:
        current = asyncio.current_task()
        assert current is not None
        handlers.append(current)
        await original_start(session)

    async def blocked_request(session: BridgeSession, msg: dict[str, Any]) -> None:
        request_entered.set()
        await request_release.wait()
        await original_dispatch(session, msg)

    async def blocked_close(session: BridgeSession) -> None:
        close_entered.set()
        await original_close(session)
        teardown_entered.set()
        await teardown_release.wait()
        if completion == "error":
            raise RuntimeError("fixture teardown failure")

    monkeypatch.setattr(BridgeSession, "start", record_start)
    monkeypatch.setattr(BridgeSession, "_dispatch", blocked_request)
    monkeypatch.setattr(BridgeSession, "aclose", blocked_close)
    sock = tmp_path / "serve.sock"
    server = Server(sock, idle_timeout=0.3, enable_lease=False)
    host = asyncio.create_task(server.serve_forever())
    writer = None
    try:
        await _await_socket(sock)
        _reader, writer = await open_attached_session(
            sock, str(_write_bridge_config(tmp_path)))
        writer.write(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        await writer.drain()
        await asyncio.wait_for(request_entered.wait(), timeout=5)
        writer.close()
        await asyncio.wait_for(close_entered.wait(), timeout=5)
        if completion == "cancel":
            handlers[0].cancel()
            await asyncio.sleep(0)
        assert server._control_dispatch({
            "op": "drain", "token": server._control_token})["busy_sessions"] == 1
        server._last_active = time.monotonic() - 10
        server._maybe_idle_evict()
        assert not server._stop.is_set()
        request_release.set()
        await asyncio.wait_for(teardown_entered.wait(), timeout=5)
        assert server._control_dispatch({
            "op": "drain", "token": server._control_token})["busy_sessions"] == 1
        server._last_active = time.monotonic() - 10
        server._maybe_idle_evict()
        assert not server._stop.is_set()
        teardown_release.set()
        await asyncio.wait_for(
            asyncio.gather(*handlers, return_exceptions=True), timeout=5)
        assert server._control_dispatch({
            "op": "drain", "token": server._control_token})["busy_sessions"] == 0
        assert server.attached == 0
    finally:
        request_release.set()
        teardown_release.set()
        if writer is not None:
            writer.close()
        await asyncio.gather(*handlers, return_exceptions=True)
        server.stop()
        await asyncio.wait_for(host, timeout=5)


@pytest.mark.skipif(not _HAS_AF_UNIX, reason="POSIX broken-symlink bind")
async def test_serve_forever_binds_over_a_broken_symlink(tmp_path: Path) -> None:
    """Regression test: on POSIX the fixed cutover handle is a symlink to a
    generation-specific socket. If the promoted daemon it pointed at later
    exits (idle-evicted, crashed) and its generation socket is gone, the
    fixed handle becomes a *broken* symlink. Path.exists() follows symlinks
    and returns False for a broken one, so a naive `if path.exists():
    unlink()` guard would leave the dangling symlink in place and
    asyncio.start_unix_server() would then fail to bind over it -- wedging
    respawn. serve_forever() must clear a broken symlink too."""
    sock = tmp_path / "serve.sock"
    # A symlink to a target that never existed -- broken by construction.
    sock.symlink_to(tmp_path / "serve-g-does-not-exist.sock")
    assert sock.is_symlink()
    assert not sock.exists()  # confirms it's genuinely broken

    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        await _await_socket(sock)
        assert not sock.is_symlink(), "bind must replace the broken symlink"
        assert (await _request(sock, {"op": "ping"}))["ok"] is True
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)
