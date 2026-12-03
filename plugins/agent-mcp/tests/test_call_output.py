"""Synthetic complete MCP results through the cold and resident CLI renderers."""

from __future__ import annotations

from typing import Any
from pathlib import Path
import asyncio
import base64
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent_mcp import __main__ as cli
from agent_mcp import client, execution_context, incoming, ipc, serve, source_serving
from agent_mcp.config import AuthSpec, BridgeConfig, ServerSpec


def _artifact_result(kind: str) -> dict[str, Any]:
    block: dict[str, Any]
    if kind == "link":
        block = {"type": "resource_link", "uri": "https://example.com/archive.zip",
                 "name": "archive.zip", "mimeType": "application/zip", "size": 40_000_000}
    elif kind == "text":
        block = {"type": "resource", "resource": {
            "uri": "file:///report.txt", "mimeType": "text/plain",
            "text": "report\n\u03bb\r\n\"quoted\""}}
    else:
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("report.txt", "synthetic report\n")
        block = {"type": "resource", "resource": {
            "uri": "file:///archive.zip", "mimeType": "application/zip",
            "blob": base64.b64encode(data.getvalue()).decode("ascii")}}
    return {"content": [block], "isError": False,
            "_meta": {"example/provenance": "synthetic"}, "extension": {"kept": True}}


@pytest.mark.parametrize("kind", ["blob", "text", "link"])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("is_error", [False, True])
def test_complete_results_survive_both_cli_paths(
    kind: str, mixed: bool, is_error: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    result = _artifact_result(kind)
    result["isError"] = is_error
    if mixed:
        result["content"].insert(0, {"type": "text", "text": "artifact ready"})
        result["structuredContent"] = {"count": 1}
    session = SimpleNamespace(call_tool=AsyncMock(return_value=result))
    context = Mock()
    context.__aenter__ = AsyncMock(return_value=session)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(client, "OneShotSession", Mock(return_value=context))
    selected = Mock()
    monkeypatch.setattr(incoming, "require_selected", selected)

    cfg = BridgeConfig(server=ServerSpec(type="stdio", command=["unused"]), auth=AuthSpec())
    rc = asyncio.run(cli._run_call(cfg, "download", {}))
    cold = capsys.readouterr()
    selected.assert_called_once_with()
    assert rc == int(is_error)
    payload = cold.err if is_error else cold.out
    assert not (cold.out if is_error else cold.err)
    assert json.loads(payload) == result
    if kind == "blob":
        resource = json.loads(payload)["content"][-1]["resource"]
        with zipfile.ZipFile(io.BytesIO(base64.b64decode(resource["blob"]))) as archive:
            assert archive.read("report.txt") == b"synthetic report\n"

    # Execute the real resident renderer, then the real CLI's existing IPC consumer.
    pool = Mock(call=AsyncMock(return_value=result))
    monkeypatch.setattr(source_serving, "installed_generation", lambda version: (None, "test"))
    server = serve.Server(tmp_path / "unused.sock", pool=pool, enable_lease=False)
    monkeypatch.setattr(serve, "request_root", lambda req: tmp_path)
    resident_cfg = SimpleNamespace(source_path=tmp_path / "bridge.yaml")
    monkeypatch.setattr(execution_context, "load_config", lambda *a, **kw: resident_cfg)
    response = asyncio.run(server._dispatch({"op": "call", "bridge": "example", "tool": "download",
                                            "result_format": "mcp-result/v1"}))
    incoming.validate_call_reply(response)
    monkeypatch.setattr(ipc, "serve_socket_if_available", lambda: tmp_path / "unused.sock")
    monkeypatch.setattr(ipc, "call_via_socket", AsyncMock(return_value=response))
    assert cli._try_serve_call("example", "download", {}, no_serve=False) == rc
    assert capsys.readouterr() == cold

    # Older clients retain their original small text-only response contract.
    legacy = asyncio.run(server._dispatch({"op": "call", "bridge": "example", "tool": "download"}))
    assert legacy["content"] == ("artifact ready" if mixed else "")
    pool.call.reset_mock()
    refused = asyncio.run(server._dispatch({"op": "call", "bridge": "example", "tool": "download",
                                           "result_format": "unsupported"}))
    assert refused == {"ok": False, "error": "unsupported call result format"}
    pool.call.assert_not_called()


@pytest.mark.parametrize("result,expected", [
    ({"content": [{"type": "text", "text": "first"}, {"type": "text", "text": "last\n"}],
      "structuredContent": {"ignored": True}}, "first\nlast\n"),
    ({"structuredContent": {"count": 2}}, '{"count": 2}\n'),
    ({"content": [], "structuredContent": False}, 'false\n'),
    ({"content": []}, ""),
])
def test_legacy_output_unchanged(result: dict[str, Any], expected: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli._emit_call_output(client.result_output(result), client.result_structured(result),
                                 False, tool="example") == 0
    assert capsys.readouterr() == (expected, "")


def test_unknown_non_text_content_is_preserved() -> None:
    result = {"content": [{"type": "future", "data": {"unknown": True}}]}
    assert json.loads(client.result_output(result)) == result


def test_cold_selection_refusal_precedes_session(monkeypatch: pytest.MonkeyPatch) -> None:
    factory = Mock()
    monkeypatch.setattr(client, "OneShotSession", factory)
    monkeypatch.setattr(incoming, "require_selected", Mock(side_effect=incoming.AdmissionRefused("stale")))
    with pytest.raises(incoming.AdmissionRefused, match="stale"):
        cfg = BridgeConfig(server=ServerSpec(type="stdio", command=["unused"]), auth=AuthSpec())
        asyncio.run(cli._run_call(cfg, "download", {}))
    factory.assert_not_called()


def test_resident_authentication_refusal_precedes_pool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source_serving, "installed_generation", lambda version: (None, "test"))
    pool = Mock(call=AsyncMock())
    server = serve.Server(tmp_path / "unused.sock", pool=pool, enable_lease=False)
    server._token = "synthetic-secret"
    assert asyncio.run(server._dispatch({"op": "call"})) == {"ok": False, "error": "unauthorized"}
    pool.call.assert_not_called()


@pytest.mark.parametrize("escaped", [False, True])
def test_large_resident_result_uses_artifact_sized_frame(monkeypatch: pytest.MonkeyPatch, escaped: bool) -> None:
    # Above asyncio's default 64 KiB, without logging any encoded artifact bytes.
    result = _artifact_result("text")
    result["content"][0]["resource"]["text"] = "synthetic" * 10_000
    if escaped:
        result = _artifact_result("link")
        result["structuredContent"] = {"escaped": '"' * (12 * 1024 * 1024)}
        assert len(json.dumps(result).encode()) < 32 * 1024 * 1024
    response = {"ok": True, "content": client.result_output(result),
                "structured": client.result_structured(result), "isError": False}
    limits = []

    async def connect(path: Any, *, limit: Any=None) -> Any:
        limits.append(limit)
        reader = asyncio.StreamReader(limit=limit)
        frame = (json.dumps(response) + "\n").encode()
        assert not escaped or len(frame) > 64 * 1024 * 1024
        reader.feed_data(frame)
        reader.feed_eof()
        return reader, SimpleNamespace(write=Mock(), drain=AsyncMock(), close=Mock(),
                                      wait_closed=AsyncMock()), None

    async def qualify(reader: Any, writer: Any, token: Any, req: Any) -> Any:
        return req

    monkeypatch.setattr(ipc, "_connect", connect)
    monkeypatch.setattr(ipc, "_qualified_request", qualify)
    monkeypatch.setattr(incoming, "ensure_current", lambda path: None)
    monkeypatch.setattr(execution_context, "request_fields", lambda *a: {})
    reply = asyncio.run(ipc.request_via_socket("unused", {"op": "call", "bridge": "example"}))
    assert reply is not None
    assert limits == [256 * 1024 * 1024]
    assert bool(json.loads(reply["content"]) == result)
    assert bool(reply["structured"] == result.get("structuredContent"))


@pytest.mark.parametrize("advertised", [None, "future", "mcp-result/v1"])
def test_call_format_negotiation_precedes_application(monkeypatch: pytest.MonkeyPatch, advertised: str | None) -> None:
    monkeypatch.setattr(ipc, "supports_context", lambda reply: True)
    monkeypatch.setattr(ipc, "capture_context", lambda bridge: {"synthetic": True})
    writer = Mock(write=Mock(), drain=AsyncMock())

    async def qualify() -> Any:
        reader = asyncio.StreamReader()
        reader.feed_data((json.dumps({"call_result_format": advertised}) + "\n").encode())
        return await ipc._qualified_request(reader, writer, None, {"op": "call"})

    if advertised == "mcp-result/v1":
        assert asyncio.run(qualify())["result_format"] == advertised
    else:
        with pytest.raises(OSError, match="cannot preserve non-text"):
            asyncio.run(qualify())
    assert writer.write.call_count == 1
    assert json.loads(writer.write.call_args.args[0]) == {"op": "ping"}
