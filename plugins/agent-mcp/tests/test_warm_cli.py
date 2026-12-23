"""Tests for zombie-proof serve lifecycle and scoped CLI warm MCP reuse."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from agent_mcp import __main__ as cli
from agent_mcp import warm_cli
from agent_mcp.config import parse_config
from agent_mcp.serve import Server, WarmPool, request_via_socket, serve_socket_if_available

# Minimal stdio MCP server that returns its own PID on `whoami` so tests can
# prove whether two CLI invocations reused the exact same warm upstream child.
_PID_CHILD = (
    "import os,sys,json\n"
    "for line in sys.stdin:\n"
    "    line=line.strip()\n"
    "    if not line: continue\n"
    "    m=json.loads(line)\n"
    "    mid=m.get('id'); method=m.get('method')\n"
    "    if mid is None: continue\n"
    "    if method=='initialize':\n"
    "        r={'protocolVersion':'2025-06-18','capabilities':{},"
    "'serverInfo':{'name':'pid-echo'}}\n"
    "    elif method=='tools/list':\n"
    "        r={'tools':[{'name':'whoami','description':'Return child PID',"
    "'inputSchema':{'type':'object','properties':{'tag':{'type':'string'}}}}]}\n"
    "    elif method=='tools/call':\n"
    "        a=m.get('params',{}).get('arguments',{})\n"
    "        r={'content':[{'type':'text','text':json.dumps({'pid':os.getpid(),'args':a})}]}\n"
    "    else:\n"
    "        r={}\n"
    "    sys.stdout.write(json.dumps({'jsonrpc':'2.0','id':mid,'result':r})+'\\n')\n"
    "    sys.stdout.flush()\n"
)


def _write_bridge(tmp_path: Path, name: str = "pidbridge.yaml") -> Path:
    cfg = {
        "server": {"type": "stdio", "command": [sys.executable, "-c", _PID_CHILD]},
        "auth": {"kind": "none"},
    }
    path = tmp_path / name
    path.write_text(json.dumps(cfg), encoding="utf-8")
    return path


async def _wait_ready(sock: Path, timeout: float = 3.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if serve_socket_if_available(sock) is not None:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"server never bound {sock}")


async def test_ping_does_not_defeat_idle_eviction(tmp_path: Path) -> None:
    """Repeated health pings must not keep an otherwise idle host alive."""
    sock = tmp_path / "serve.sock"
    server = Server(sock, idle_timeout=0.3, enable_lease=False, publish_control=False)
    task = asyncio.create_task(server.serve_forever())
    try:
        await _wait_ready(sock)
        # Send pings partway through the idle window; if ping reset _last_active
        # each time, the host would stay alive well past 0.45s.
        for _ in range(2):
            reply = await request_via_socket(sock, {"op": "ping"}, skip_admission=True)
            assert reply and reply["ok"] is True
            await asyncio.sleep(0.08)
        await asyncio.wait_for(task, timeout=1.5)
    finally:
        if not task.done():
            server.stop()
            await asyncio.wait_for(task, timeout=2.0)
    assert serve_socket_if_available(sock) is None


async def test_max_lifetime_evicts_idle_host(tmp_path: Path) -> None:
    """A host with max_lifetime self-evicts once the ceiling passes."""
    sock = tmp_path / "serve.sock"
    server = Server(
        sock, idle_timeout=60.0, max_lifetime=0.2,
        enable_lease=False, publish_control=False,
    )
    task = asyncio.create_task(server.serve_forever())
    try:
        await _wait_ready(sock)
        await asyncio.wait_for(task, timeout=2.0)
    finally:
        if not task.done():
            server.stop()
            await asyncio.wait_for(task, timeout=2.0)


async def test_warmpool_bounded_eviction_on_hung_close_and_active_lease() -> None:
    """A hung __aexit__ or stuck active lease must not wedge WarmPool eviction."""
    pool = WarmPool(idle_timeout=0.05, evict_timeout=0.1, close_timeout=0.1)

    class _HungSession:
        cfg = parse_config({"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}})

        async def __aexit__(self, *_: Any) -> None:
            await asyncio.sleep(60.0)

    class _GoodSession:
        cfg = parse_config({"server": {"type": "http", "url": "http://127.0.0.1:9"}, "auth": {"kind": "none"}})
        closed = False

        async def __aexit__(self, *_: Any) -> None:
            self.closed = True

    from agent_mcp.warm_pool import _WarmEntry

    hung_entry = _WarmEntry(_HungSession())  # type: ignore[arg-type]
    hung_entry.active = 1
    hung_entry.idle.clear()
    good_sess = _GoodSession()
    good_entry = _WarmEntry(good_sess)  # type: ignore[arg-type]
    good_entry.last_used = time.monotonic() - 10.0

    pool._entries["hung"] = hung_entry
    pool._entries["good"] = good_entry
    pool._key_locks["hung"] = asyncio.Lock()
    pool._key_locks["good"] = asyncio.Lock()

    # sweep_idle evicts the idle good entry without hanging on the stuck one.
    await asyncio.wait_for(pool.sweep_idle(), timeout=1.0)
    assert good_sess.closed is True
    assert "good" not in pool._entries

    # close_all bounds the stuck active lease + hung __aexit__ and drops it.
    await asyncio.wait_for(pool.close_all(), timeout=1.5)
    assert pool.size == 0


async def test_server_close_bounds_hung_busy_connection(tmp_path: Path) -> None:
    """Shutdown cancels a wedged busy handler after close_grace and cleans up."""
    sock = tmp_path / "serve.sock"
    server = Server(
        sock, idle_timeout=0, close_grace=0.15,
        enable_lease=False, publish_control=False,
    )
    entered = asyncio.Event()
    orig_dispatch = server._dispatch

    async def _slow_dispatch(req: dict[str, Any]) -> dict[str, Any]:
        if req.get("op") == "call":
            entered.set()
            await asyncio.sleep(60.0)
        return await orig_dispatch(req)

    server._dispatch = _slow_dispatch  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve_forever())
    await _wait_ready(sock)

    caller = asyncio.create_task(
        request_via_socket(sock, {"op": "call", "bridge": "x", "tool": "t"}, skip_admission=True)
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    server.stop()
    await asyncio.wait_for(task, timeout=2.0)
    with pytest.raises(Exception):
        await asyncio.wait_for(caller, timeout=2.0)
    assert serve_socket_if_available(sock) is None


def test_resolve_warm_scope_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_MCP_WARM_SCOPE", raising=False)
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    assert warm_cli.resolve_warm_scope() == "default"
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "abc-123")
    assert warm_cli.resolve_warm_scope() == "session:abc-123"
    monkeypatch.setenv("AGENT_MCP_WARM_SCOPE", "env-scope")
    assert warm_cli.resolve_warm_scope() == "env-scope"
    assert warm_cli.resolve_warm_scope("explicit") == "explicit"


def test_owner_pid_watchdog_triggers_on_process_exit() -> None:
    fired = threading.Event()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.15)"])
    stop_event, _ = warm_cli._install_owner_watchdog(
        child.pid, fired.set, interval=0.05, grace=0.0,
    )
    try:
        child.wait(timeout=5.0)
        assert fired.wait(timeout=3.0) is True
    finally:
        stop_event.set()


def test_cli_warm_call_tools_isolation_and_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """End-to-end: call --warm reuses one child PID per scope, isolates across
    scopes, serves tools --warm, and cleans up via warm stop."""
    home = tmp_path / "mcp-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_MCP_HOME", str(home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    monkeypatch.delenv("AGENT_MCP_CALL_WARM", raising=False)
    bridge = _write_bridge(tmp_path)

    try:
        # 1. Two calls in scope A reuse the exact same upstream child PID.
        assert cli.main([
            "call", "--warm", "--warm-scope", "scope-a", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"first"}',
        ]) == 0
        out1 = json.loads(capsys.readouterr().out)

        assert cli.main([
            "call", "--warm", "--warm-scope", "scope-a", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"second"}',
        ]) == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out1["pid"] == out2["pid"]
        assert out1["args"] == {"tag": "first"}
        assert out2["args"] == {"tag": "second"}

        # 2. `tools --warm --json` and `--tool whoami` query the warm host.
        assert cli.main([
            "tools", "--warm", "--warm-scope", "scope-a", "--json", str(bridge),
        ]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert [t["name"] for t in listed["tools"]] == ["whoami"]

        assert cli.main([
            "tools", "--warm", "--warm-scope", "scope-a", "--tool", "whoami",
            "--json", str(bridge),
        ]) == 0
        described = json.loads(capsys.readouterr().out)
        assert described["tool"]["name"] == "whoami"
        assert "tag" in described["tool"]["inputSchema"]["properties"]

        # 3. A different scope gets its own isolated warm host and child PID.
        assert cli.main([
            "call", "--warm", "--warm-scope", "scope-b", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"other"}',
        ]) == 0
        out_b = json.loads(capsys.readouterr().out)
        assert out_b["pid"] != out1["pid"]

        # 4. `warm status --json` reports both live hosts.
        assert cli.main(["warm", "status", "--json"]) == 0
        status = json.loads(capsys.readouterr().out)
        scopes = {h["scope"]: h for h in status["hosts"]}
        assert scopes["scope-a"]["alive"] is True
        assert scopes["scope-b"]["alive"] is True
        assert scopes["scope-a"]["sessions"] >= 1
    finally:
        # 5. `warm stop --all --json` shuts down every warm host cleanly.
        assert cli.main(["warm", "stop", "--all", "--json"]) == 0
        stopped = json.loads(capsys.readouterr().out)
        assert len(stopped["stopped"]) >= 1

    # Give hosts a moment to release handles, then confirm no live hosts remain.
    time.sleep(0.2)
    assert cli.main(["warm", "status", "--json"]) == 0
    after = json.loads(capsys.readouterr().out)
    assert all(not h["alive"] for h in after["hosts"])


def test_warm_reclaims_stale_handle_and_tools_missing_returns_nonzero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A dead warm host's stale handle is reclaimed cleanly on next --warm call."""
    home = tmp_path / "mcp-home"
    home.mkdir()
    monkeypatch.setenv("AGENT_MCP_HOME", str(home))
    monkeypatch.setenv("COPILOT_EXTENSIONS_TEST_CONTAINED", "1")
    bridge = _write_bridge(tmp_path)

    sock = warm_cli.warm_socket_path("stale-scope", home)
    sock.parent.mkdir(parents=True, exist_ok=True)
    # Plant a dead loopback endpoint sidecar (Windows) or stale file (POSIX).
    if warm_cli.ipc._HAS_AF_UNIX:
        sock.write_text("stale", encoding="utf-8")
    else:
        warm_cli.ipc._endpoint_path(sock).write_text(
            json.dumps({"port": 1, "token": "dead"}), encoding="utf-8",
        )

    try:
        assert cli.main([
            "call", "--warm", "--warm-scope", "stale-scope", "--warm-ttl", "30",
            str(bridge), "whoami", '{"tag":"recovered"}',
        ]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["args"] == {"tag": "recovered"}

        assert cli.main([
            "tools", "--warm", "--warm-scope", "stale-scope", "--tool", "does-not-exist",
            str(bridge),
        ]) == 1
        assert "not found" in capsys.readouterr().err
    finally:
        cli.main(["warm", "stop", "--all", "--json"])
        capsys.readouterr()
