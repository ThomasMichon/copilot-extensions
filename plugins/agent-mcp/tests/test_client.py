"""End-to-end tests for the one-shot upstream client + the ``call`` verb.

Uses a real stdio MCP child (mirroring ``test_stdio``) so the initialize
handshake, ``tools/list`` pagination path, and ``tools/call`` passthrough are
exercised over an actual transport, not a mock.
"""

from __future__ import annotations

from typing import Any
from pathlib import Path
import asyncio
import sys

import pytest

from agent_mcp.__main__ import main
from agent_mcp.client import (
    OneShotSession,
    UpstreamError,
    result_is_error,
    result_structured,
    result_text,
)
from agent_mcp.config import parse_config

# A minimal stdio MCP server: answers initialize, tools/list, tools/call.
MCP_CHILD = r"""
import sys, json
TOOLS = [
  {"name":"greet","description":"Greet someone.",
   "inputSchema":{"type":"object","properties":{"name":{"type":"string"}},
                  "required":["name"]}},
  {"name":"boom","description":"Always errors.",
   "inputSchema":{"type":"object","properties":{}}},
  {"name":"structured","description":"Returns structured content.",
   "inputSchema":{"type":"object","properties":{}}},
]
def handle(m):
    mid = m.get("id"); method = m.get("method")
    if method == "initialize":
        return {"jsonrpc":"2.0","id":mid,"result":{
            "protocolVersion":"2025-06-18",
            "serverInfo":{"name":"fixture","version":"1"},"capabilities":{}}}
    if method == "tools/list":
        return {"jsonrpc":"2.0","id":mid,"result":{"tools":TOOLS}}
    if method == "tools/call":
        p = m.get("params") or {}; name = p.get("name"); args = p.get("arguments") or {}
        if name == "greet":
            return {"jsonrpc":"2.0","id":mid,"result":{"content":[
                {"type":"text","text":"hello "+str(args.get("name",""))}]}}
        if name == "boom":
            return {"jsonrpc":"2.0","id":mid,"result":{
                "content":[{"type":"text","text":"kaboom"}],"isError":True}}
        if name == "structured":
            return {"jsonrpc":"2.0","id":mid,"result":{
                "content":[],"structuredContent":{"ok":True}}}
        if name == "artifact":
            blocks = [{"type":"resource", "resource":{
                "uri":"file:///report.txt", "mimeType":"text/plain", "text":"sample" * 15000}}]
            if args.get("mixed"):
                blocks.insert(0, {"type":"text", "text":"report ready"})
            return {"jsonrpc":"2.0","id":mid,"result":{
                "content":blocks,"_meta":{"fixture":True},"isError":False}}
        return {"jsonrpc":"2.0","id":mid,"result":{
            "content":[{"type":"text","text":"ran "+str(name)}]}}
    if mid is not None:
        return {"jsonrpc":"2.0","id":mid,"result":{}}
    return None
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    r = handle(json.loads(line))
    if r is not None:
        sys.stdout.write(json.dumps(r)+"\n"); sys.stdout.flush()
"""


def _cfg(extra: dict[str, Any] | None = None) -> Any:
    data = {
        "server": {"type": "stdio", "command": [sys.executable, "-c", MCP_CHILD]},
        "auth": {"kind": "none"},
    }
    if extra:
        data.update(extra)
    return parse_config(data)


def _write_cfg(tmp_path: Path, extra: dict[str, Any] | None = None) -> Any:
    import json as _json

    data = {
        "server": {"type": "stdio", "command": [sys.executable, "-c", MCP_CHILD]},
        "auth": {"kind": "none"},
    }
    if extra:
        data.update(extra)
    p = tmp_path / "fixture.json"
    p.write_text(_json.dumps(data), encoding="utf-8")
    return p


async def test_oneshot_list_and_call() -> None:
    async with OneShotSession(_cfg()) as sess:
        tools = await sess.list_tools()
        assert {t["name"] for t in tools} == {"greet", "boom", "structured"}
        assert sess.server_info.get("name") == "fixture"

        res = await sess.call_tool("greet", {"name": "Cave"})
        assert result_text(res) == "hello Cave"
        assert not result_is_error(res)


async def test_oneshot_error_and_structured() -> None:
    async with OneShotSession(_cfg()) as sess:
        err = await sess.call_tool("boom", {})
        assert result_is_error(err)
        assert result_text(err) == "kaboom"

        st = await sess.call_tool("structured", {})
        assert result_structured(st) == {"ok": True}
        assert result_text(st) == ""


async def test_oneshot_tool_filter() -> None:
    async with OneShotSession(_cfg({"tools": {"allow": ["greet"]}})) as sess:
        tools = await sess.list_tools()
        assert [t["name"] for t in tools] == ["greet"]
        with pytest.raises(UpstreamError, match="blocked by bridge tools filter"):
            await sess.call_tool("boom", {})


async def test_oneshot_call_tool_honors_input_gate() -> None:
    # The `agent-mcp call` one-shot path must not bypass an `input_gate`
    # decorator -- a config-declared write-protection has to hold regardless
    # of which surface (bridge daemon vs one-shot) invokes the tool.
    cfg = _cfg({"decorators": [{
        "type": "input_gate",
        "match_tools": ["greet"],
        "deny_when": {"path": "name", "equals": "forbidden"},
        "on_deny": "error",
        "reason": "denied by test policy",
    }]})
    async with OneShotSession(cfg) as sess:
        ok = await sess.call_tool("greet", {"name": "Cave"})
        assert result_text(ok) == "hello Cave"

        with pytest.raises(UpstreamError, match="denied by test policy"):
            await sess.call_tool("greet", {"name": "forbidden"})


def test_call_verb_success(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _write_cfg(tmp_path)
    rc = main(["call", str(cfg), "greet", '{"name": "Cave"}'])
    out = capsys.readouterr().out
    assert rc == 0
    assert out.strip() == "hello Cave"


def test_call_verb_arguments_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _write_cfg(tmp_path)
    rc = main(["call", str(cfg), "greet", "--arguments", '{"name": "Mantis-Counter"}'])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "hello Mantis-Counter"


def test_call_verb_request_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _write_cfg(tmp_path)
    req = tmp_path / "req.json"
    req.write_text('{"arguments": {"name": "Iris"}}', encoding="utf-8")
    rc = main(["call", str(cfg), "greet", "--request-file", str(req)])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "hello Iris"


def test_call_verb_tool_error_exit_code(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _write_cfg(tmp_path)
    rc = main(["call", str(cfg), "boom", "{}"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "kaboom" in captured.err


def test_call_verb_structured_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _write_cfg(tmp_path)
    rc = main(["call", str(cfg), "structured", "{}"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == '{"ok": true}'


@pytest.mark.parametrize("mixed", [False, True])
async def test_artifact_delivery_real_stdio_and_resident_ipc(tmp_path: Path, capsys: pytest.CaptureFixture[str], mixed: bool) -> None:
    import json

    from agent_mcp.__main__ import _emit_call_output, _run_call
    from agent_mcp.config import load_config
    from agent_mcp.ipc import call_via_socket, request_via_socket, serve_socket_if_available
    from agent_mcp.serve import Server

    cfg = _write_cfg(tmp_path)
    assert await _run_call(load_config(str(cfg)), "artifact", {"mixed": mixed}) == 0
    cold = capsys.readouterr()
    result = json.loads(cold.out)
    assert result["content"][-1]["resource"]["text"] == "sample" * 15000
    assert result["_meta"] == {"fixture": True}
    sock = tmp_path / "artifact.sock"
    server = Server(sock)
    task = asyncio.create_task(server.serve_forever())
    try:
        for _ in range(50):
            if serve_socket_if_available(str(sock)):
                break
            await asyncio.sleep(0.05)
        assert serve_socket_if_available(str(sock)) == sock
        response = await call_via_socket(sock, str(cfg), "artifact", {"mixed": mixed})
        assert response["ok"]
        assert _emit_call_output(response["content"], response["structured"],
                                 response["isError"], tool="artifact") == 0
        assert capsys.readouterr() == cold
    finally:
        await request_via_socket(sock, {"op": "shutdown"})
        await asyncio.wait_for(task, timeout=5)


def test_call_verb_requires_bridge_and_tool(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["call", "only-one-arg"])
    assert rc == 2
    assert "required" in capsys.readouterr().err


# A stdio child that reads forever but never replies -- proves the one-shot
# bounds its wait instead of hanging on a silent upstream.
SILENT_CHILD = "import sys\nfor _ in sys.stdin:\n    pass\n"


@pytest.mark.parametrize("startup_delay", [0.0, 1.0])
async def test_oneshot_times_out_on_silent_upstream(monkeypatch: pytest.MonkeyPatch, startup_delay: float) -> None:
    import pytest

    from agent_mcp.client import UpstreamError
    from agent_mcp.transports.stdio import StdioTransport

    real_start = StdioTransport.start

    async def delayed_start(transport: StdioTransport) -> None:
        await asyncio.sleep(startup_delay)
        await real_start(transport)

    monkeypatch.setattr(StdioTransport, "start", delayed_start)

    cfg = parse_config({
        "server": {"type": "stdio", "command": [sys.executable, "-c", SILENT_CHILD]},
        "auth": {"kind": "none"},
        "timeout": 10.0,
    })
    stages: list[str] = []

    def on_stage(stage: str) -> None:
        stages.append(stage)
        if stage == "handshake":
            # Keep the short response deadline independent of real process startup.
            cfg.timeout = 0.5

    session = OneShotSession(cfg, on_stage=on_stage)
    with pytest.raises(UpstreamError, match="initialize: upstream did not respond within 0.5s"):
        async with session:
            pass  # the initialize handshake itself must time out
    assert session.stage == "handshake"
    assert stages == ["auth", "transport-connect", "handshake"]


async def test_oneshot_tears_down_transport_when_init_fails() -> None:
    """A handshake failure must still close the transport (no leaked child)."""
    import pytest

    from agent_mcp.client import UpstreamError
    from agent_mcp.transports.base import Transport

    class _StuckTransport(Transport):
        def __init__(self) -> None:
            self._emit = None
            self.started = self.ended = self.closed = False

        async def start(self) -> None:
            self.started = True

        async def send(self, msg: dict[str, Any]) -> None:
            pass  # never replies -> initialize times out

        async def end_input(self) -> None:
            self.ended = True

        async def aclose(self) -> None:
            self.closed = True

    cfg = parse_config({
        "server": {"type": "stdio", "command": [sys.executable, "-c", SILENT_CHILD]},
        "auth": {"kind": "none"},
        "timeout": 0.2,
    })
    stuck = _StuckTransport()
    with pytest.raises(UpstreamError):
        async with OneShotSession(cfg, transport=stuck):
            pass
    assert stuck.started
    assert stuck.closed  # __aexit__ is skipped on __aenter__ failure; we clean up anyway


async def test_oneshot_bounds_a_transport_start_that_never_returns() -> None:
    """Regression test for the downstream tracker.

    ``_negotiate`` already bounds each individual JSON-RPC request via
    ``cfg.timeout`` (see ``test_oneshot_times_out_on_silent_upstream`` above),
    but ``transport.start()`` itself -- subprocess spawn, the auth injector's
    command, pipe setup -- previously had no bound at all. A transport whose
    ``start()`` never returns (observed live as a hung upstream launch) left
    ``__aenter__`` suspended forever. Because a resident ``serve`` daemon opens
    sessions while holding a per-bridge ``asyncio.Lock`` (WarmPool), that one
    hang didn't just fail a single call -- it wedged *every* subsequent call to
    that bridge permanently, with no way to recover short of restarting the
    daemon. ``__aenter__`` must bound the whole connect+negotiate sequence, not
    just the negotiate half.
    """
    import time

    from agent_mcp.transports.base import Transport

    class _NeverStartsTransport(Transport):
        def __init__(self) -> None:
            self.started = False
            self.closed = False

        async def start(self) -> None:
            # Never returns -- simulates a spawn that hangs before the child
            # even forks (the exact shape observed live: zero child processes
            # ever appeared under the serve daemon during the hang).
            await asyncio.Event().wait()
            self.started = True  # unreachable

        async def send(self, msg: dict[str, Any]) -> None:
            pass

        async def end_input(self) -> None:
            pass

        async def aclose(self) -> None:
            self.closed = True

    cfg = parse_config({
        "server": {"type": "stdio", "command": [sys.executable, "-c", SILENT_CHILD]},
        "auth": {"kind": "none"},
        "timeout": 0.2,
    })
    stuck = _NeverStartsTransport()
    start = time.monotonic()
    with pytest.raises(UpstreamError, match="did not start"):
        async with OneShotSession(cfg, transport=stuck):
            pass
    elapsed = time.monotonic() - start
    # Bounded by cfg.timeout (0.2s), not hanging forever; generous slack for
    # scheduling jitter under a loaded test runner.
    assert elapsed < 5.0
    assert stuck.closed  # cleaned up even though it never finished starting

