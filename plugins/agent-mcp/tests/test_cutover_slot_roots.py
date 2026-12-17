"""Installation-root spelling checks for agent_mcp.cutover, source_serving, and incoming."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_mcp import cutover as _cutover
from agent_mcp import forward as _forward
from agent_mcp import incoming as _incoming
from agent_mcp import source_serving as _source_serving


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
def test_installation_root_accepts_extended_length_spelling(tmp_path: Path) -> None:
    root = tmp_path / "install"
    root.mkdir()
    extended = Path("\\\\?\\" + str(root.resolve()))
    assert _cutover._same_directory(root, extended)
    assert _source_serving.same_directory(extended, root)
    assert not _cutover._same_directory(root, tmp_path / "other")


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
def test_installation_matches_accepts_extended_and_plain_spellings(
    tmp_path: Path,
) -> None:
    root = tmp_path / "install"
    other = tmp_path / "other"
    root.mkdir()
    other.mkdir()
    plain = str(root.resolve())
    extended = "\\\\?\\" + plain
    extended_path = Path(extended)

    assert _source_serving.installation_matches({"runtime_root": plain}, extended_path)
    assert _source_serving.installation_matches({"runtime_root": extended}, root)
    assert not _source_serving.installation_matches({"runtime_root": str(other)}, extended_path)
    assert not _source_serving.installation_matches({"runtime_root": "install"}, extended_path)


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
def test_near_max_path_keeps_extended_physical_root_separate_from_advertised_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    # Build a root near Windows MAX_PATH (260) so the root itself fits plain Win32
    # while its ``current-version`` child crosses 260 characters.
    base = tmp_path.resolve()
    segments: list[str] = []
    current = base
    while len(str(current)) < 210:
        segments.append("d" * 30)
        current = current / ("d" * 30)
    pad = max(1, 250 - len(str(current)) - 1)
    root = current / ("r" * pad)
    extended_root = Path("\\\\?\\" + str(root))
    extended_root.mkdir(parents=True)
    version = "0.6.1-dev1+source." + "a" * 40 + "." + "0" * 15 + "1"
    (extended_root / "current-version").write_text(version, encoding="utf-8")
    slot = extended_root / "versions" / version
    plain_root = str(root)
    assert len(plain_root) < 260
    assert len(str(root / "current-version")) > 260
    assert os.path.samefile(root, extended_root)

    monkeypatch.setattr(sys, "prefix", str(slot))
    monkeypatch.setenv(_source_serving.ADVERTISED_ROOT_ENV, plain_root)
    physical, resolved_version = _source_serving.installed_generation(version)
    assert physical == extended_root
    assert resolved_version == version
    assert _source_serving.ADVERTISED_ROOT_ENV not in os.environ

    real_read_text = Path.read_text

    def fail_plain_long_child(self: Path, *args: Any, **kwargs: Any) -> str:
        text = str(self)
        if not text.startswith("\\\\?\\") and len(text) > 260:
            raise FileNotFoundError(text)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_plain_long_child)
    server = SimpleNamespace(
        _runtime_root=physical,
        _version=version,
        _draining=False,
        _attached=0,
        _closing=False,
        _server=SimpleNamespace(is_serving=lambda: True),
        pool=SimpleNamespace(size=0),
        socket_path=tmp_path / "serve.sock",
    )
    assert _source_serving.generation_selected(server) is True
    assert _source_serving.control_ping_reply(server)["runtime_root"] == plain_root
    assert _incoming.ping_reply(server)["runtime_root"] == plain_root

    # Foreign advertised root hints are ignored without replacing physical custody.
    other = tmp_path / "other"
    other.mkdir()
    monkeypatch.setenv(_source_serving.ADVERTISED_ROOT_ENV, str(other))
    physical_again, _ = _source_serving.installed_generation(version)
    assert physical_again == extended_root
    assert _source_serving.advertised_runtime_root(server) == str(extended_root)


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
@pytest.mark.parametrize("incumbent_kind", ["plain", "extended"])
@pytest.mark.parametrize("successor_kind", ["plain", "extended"])
def test_legacy_incumbent_advertised_spelling_preserved_across_plain_and_extended_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    incumbent_kind: str, successor_kind: str,
) -> None:
    import sys
    from zdd import diagnostics, routing
    from agent_mcp import serve as _serve

    root = tmp_path / "install"
    root.mkdir()
    plain = str(root.resolve())
    extended = "\\\\?\\" + plain
    incumbent_root = Path(plain if incumbent_kind == "plain" else extended)
    successor_root = Path(plain if successor_kind == "plain" else extended)
    new_version = "0.6.1-dev1+source." + "b" * 40 + "." + "0" * 15 + "2"
    (successor_root / "current-version").write_text(new_version, encoding="utf-8")

    home = tmp_path / "sockets" / "current"
    home.mkdir(parents=True)
    fixed = home / "serve.sock"
    monkeypatch.setenv("AGENT_MCP_SERVE_SOCKET", str(fixed))
    monkeypatch.setattr(_serve, "_HAS_AF_UNIX", False)

    births: dict[int, str] = {1111: "101", 2222: "202"}
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: births.get(pid))
    monkeypatch.setattr(routing, "_pid_alive", lambda pid: pid in births)
    monkeypatch.setattr(_cutover, "pick_free_port", lambda: 23456)
    monkeypatch.setattr(
        _cutover,
        "source_data_owner",
        lambda path: 1111 if (_serve._read_endpoint(path) or {}).get("port") == 12001 else 2222,
    )

    routing.publish_active(
        home, bind="127.0.0.1", port=12002, pid=1111, version="0.6.0-dev1",
        generation=1, process_start_time="101",
    )
    _serve._endpoint_path(fixed).write_text(
        '{"port": 12001, "token": "old-data"}', encoding="utf-8",
    )
    _serve._control_token_path(home, 1111).write_text("old-control", encoding="utf-8")

    spawned: dict[str, Any] = {}

    def fake_spawn(ctx: Any, port: int) -> Any:
        spawned["ctx"] = ctx
        _serve._endpoint_path(ctx.new_socket_path).write_text(
            '{"port": 23457, "token": "new-data"}', encoding="utf-8",
        )
        # Simulate the spawned successor resolving its physical slot + advertised root.
        monkeypatch.setattr(sys, "prefix", str(successor_root / "versions" / new_version))
        if ctx.advertised_runtime_root:
            monkeypatch.setenv(_source_serving.ADVERTISED_ROOT_ENV, ctx.advertised_runtime_root)
        phys, ver = _source_serving.installed_generation(new_version)
        spawned["server"] = SimpleNamespace(
            _runtime_root=phys,
            _version=ver,
            _draining=False,
            _attached=0,
            _closing=False,
            _server=SimpleNamespace(is_serving=lambda: True),
            pool=SimpleNamespace(size=0),
            socket_path=ctx.new_socket_path,
        )
        return SimpleNamespace(pid=2222, poll=lambda: None, wait=lambda timeout: 0)

    def fake_control(host: str, port: int, token: str, req: dict[str, Any], **_kw: Any) -> dict[str, Any]:
        if port == 12002:
            return {
                "ok": True, "pong": True, "ready": True, "draining": False,
                "pid": 1111, "version": "0.6.0-dev1",
                "data_socket": str(fixed), "runtime_root": str(incumbent_root),
            }
        reply = _source_serving.control_ping_reply(spawned["server"])
        reply["pid"] = 2222
        return reply

    monkeypatch.setattr(_cutover, "spawn_passive_daemon", fake_spawn)
    monkeypatch.setattr(_cutover, "control_request", fake_control)

    layout = (new_version, successor_root / "versions" / new_version, successor_root)
    result = _cutover._run_slot_startup(layout, new_version, health_timeout=5, fixed_socket=fixed)
    assert result["ok"] is True
    assert spawned["ctx"].advertised_runtime_root == str(incumbent_root)
    assert spawned["server"]._runtime_root == successor_root

    # Pre-fix incumbent self-retirement (ready_replacement) compares via resolve() equality:
    successor_ping = _source_serving.control_ping_reply(spawned["server"])
    advertised = successor_ping["runtime_root"]
    assert isinstance(advertised, str)
    assert Path(advertised).resolve() == incumbent_root.resolve()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
def test_incoming_accepts_and_ensure_current_handle_extended_length_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "install"
    root.mkdir()
    (root / "current-version").write_text("incoming-gen", encoding="utf-8")
    plain = str(root.resolve())
    extended = "\\\\?\\" + plain
    extended_path = Path(extended)

    server = SimpleNamespace(_runtime_root=extended_path, _version="incoming-gen")
    assert _incoming.accepts(server, {"generation": "incoming-gen", "runtime_root": plain})
    assert _incoming.accepts(server, {"generation": "incoming-gen", "runtime_root": extended})
    assert not _incoming.accepts(
        server, {"generation": "incoming-gen", "runtime_root": str(tmp_path / "foreign")},
    )

    layout = ("incoming-gen", extended_path / "versions" / "incoming-gen", extended_path)
    monkeypatch.setattr(_incoming, "launch_generation", lambda: "incoming-gen")
    monkeypatch.setattr(_cutover, "_installed_slot", lambda: layout)
    monkeypatch.setattr(_cutover, "_require_selected", lambda _candidate: None)
    monkeypatch.setattr(_forward, "_ensure_serve_enabled", lambda: True)
    monkeypatch.setattr(
        _incoming,
        "_ping",
        lambda _handle: {
            "ok": True,
            "version": "incoming-gen",
            "runtime_root": plain,
            "fresh_admission": _incoming.CONTRACT,
            "ready": True,
            "draining": False,
        },
    )
    admission = _incoming.ensure_current(tmp_path / "serve.sock")
    assert admission == _incoming.Admission("incoming-gen", extended)


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
def test_require_installation_owner_accepts_plain_incumbent_from_extended_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "install"
    root.mkdir()
    plain = str(root.resolve())
    extended_path = Path("\\\\?\\" + plain)
    fixed = tmp_path / "current" / "serve.sock"
    endpoint = SimpleNamespace(pid=4242, version="0.6.0-dev1")
    reply = {
        "ok": True,
        "pong": True,
        "pid": 4242,
        "version": "0.6.0-dev1",
        "runtime_root": plain,
        "ready": True,
    }
    monkeypatch.setattr(_source_serving, "_owner_reply", lambda _fixed, _ep: reply)
    assert _source_serving.require_installation_owner(fixed, endpoint, extended_path) == reply


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
def test_custody_conduit_and_host_accept_extended_length_root_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket
    from agent_mcp import custody_conduit as _custody_conduit
    from agent_mcp import custody_contract as _custody_contract
    from agent_mcp import custody_host as _custody_host
    from agent_mcp import execution_context as _execution_context
    from agent_mcp import request_context as _request_context

    root = tmp_path / "install"
    root.mkdir()
    plain = str(root.resolve())
    extended = "\\\\?\\" + plain
    extended_path = Path(extended)

    conn = SimpleNamespace(family=socket.AF_INET)
    monkeypatch.setattr(
        _custody_conduit,
        "_exchange",
        lambda _conn, _tok, _req, _dl: {
            "ok": True,
            "pong": True,
            "custody_host": _custody_contract.host_descriptor(),
            "configuration_context": _request_context.CONTEXT_VERSION,
            "installation_root": plain,
            "ready": True,
            "draining": False,
        },
    )
    qualified = _custody_conduit._qualify_host(cast(Any, conn), "tok", extended_path, 9e9, 0)
    assert qualified["installation_root"] == plain

    host = SimpleNamespace(installation=root.resolve())
    monkeypatch.setattr(
        _execution_context, "load_config", lambda bridge, _req, _loader, **_kw: bridge,
    )
    cfg = _custody_host.CustodyHost._configuration(
        cast(Any, host),
        {
            "custody": _custody_contract.CONTRACT,
            "installation_root": extended,
            "bridge": "demo",
            "configuration_context": _request_context.capture_context("demo"),
            "execution_context": {"contract": "agent-mcp.execution-context/2", "digest": "0" * 64},
        },
    )
    assert cfg == "demo"


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length spelling")
@pytest.mark.parametrize("request_kind", ["plain", "extended"])
@pytest.mark.parametrize("backend_kind", ["plain", "extended"])
async def test_run_backend_echoes_validated_root_for_legacy_custody_host_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    request_kind: str, backend_kind: str,
) -> None:
    from agent_mcp import backend as _backend
    from agent_mcp import custody_contract as _custody_contract
    from agent_mcp import execution_context as _execution_context
    from agent_mcp import request_context as _request_context

    root = tmp_path / "install"
    root.mkdir()
    version = "0.6.1-dev1+source." + "c" * 40 + "." + "0" * 15 + "3"
    (root / "current-version").write_text(version, encoding="utf-8")
    plain = str(root.resolve())
    extended = "\\\\?\\" + plain
    request_root_str = plain if request_kind == "plain" else extended
    backend_root = Path(plain if backend_kind == "plain" else extended)

    sent: list[dict[str, Any]] = []

    async def fake_send(_writer: Any, message: dict[str, Any]) -> None:
        sent.append(message)

    server = SimpleNamespace(
        _token="tok",
        _runtime_root=backend_root,
        _version=version,
        _draining=False,
        _closing=False,
        _attached=0,
        _send=fake_send,
        _touch=lambda: None,
    )

    class _NoopSession:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def run(self) -> None:
            return None

    monkeypatch.setattr(_incoming, "launch_generation", lambda: version)
    monkeypatch.setattr(
        _execution_context, "load_config", lambda bridge, _req, _loader, **_kw: bridge,
    )
    monkeypatch.setattr(_backend, "BackendSession", _NoopSession)

    await _backend.run_backend(
        server,
        {
            "token": "tok",
            "contract": _custody_contract.CONTRACT,
            "bridge": "demo",
            "epoch": 1,
            "generation": version,
            "runtime_root": request_root_str,
            "configuration_context": _request_context.capture_context("demo"),
        },
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace()),
    )
    assert len(sent) == 1
    ack = sent[0]
    assert ack["ok"] is True
    # Legacy custody hosts check ack.get("runtime_root") == str(self.root) with raw string equality:
    assert ack["runtime_root"] == request_root_str

    # Foreign root is still rejected before sending any admission acknowledgement.
    sent.clear()
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    await _backend.run_backend(
        server,
        {
            "token": "tok",
            "contract": _custody_contract.CONTRACT,
            "bridge": "demo",
            "epoch": 1,
            "generation": version,
            "runtime_root": str(foreign),
            "configuration_context": _request_context.capture_context("demo"),
        },
        cast(Any, SimpleNamespace()),
        cast(Any, SimpleNamespace()),
    )
    assert len(sent) == 1 and sent[0]["ok"] is False


def test_installation_root_refuses_relative_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "install"
    root.mkdir()
    monkeypatch.chdir(tmp_path)
    assert not _cutover._same_directory(Path("install"), root)
    assert not _cutover._same_directory(root, Path("install"))


def test_installation_root_refuses_unresolvable_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def symlink_loop(self: Path, strict: bool = False) -> Path:
        raise RuntimeError(f"Symlink loop from {self!r}")

    root = tmp_path / "install"
    root.mkdir()
    monkeypatch.setattr(Path, "resolve", symlink_loop)
    assert not _cutover._same_directory(root, root)
