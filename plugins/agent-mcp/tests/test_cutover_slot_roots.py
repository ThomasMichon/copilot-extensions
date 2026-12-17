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
def test_installation_matches_and_canonical_root_accept_extended_spelling(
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
    assert _source_serving.canonical_runtime_root(extended_path) == root.resolve()
    missing_extended = Path("\\\\?\\" + str(tmp_path / "missing-install"))
    assert _source_serving.canonical_runtime_root(missing_extended) == missing_extended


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
    assert admission == _incoming.Admission("incoming-gen", plain)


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
