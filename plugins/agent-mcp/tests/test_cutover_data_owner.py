"""Native Unix data-listener identity refuses when a platform constant is absent."""

from __future__ import annotations

import socket
import sys
from pathlib import Path

import pytest

from agent_mcp import cutover as _cutover
from agent_mcp import serve as _serve


@pytest.mark.parametrize("missing", ["AF_UNIX", "SO_PEERCRED"])
def test_unix_data_owner_refuses_missing_socket_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    monkeypatch.setattr(_serve, "_HAS_AF_UNIX", True)
    monkeypatch.setattr(sys, "platform", "linux")
    for name, value in (("AF_UNIX", 1), ("SO_PEERCRED", 17)):
        if name == missing:
            monkeypatch.delattr(socket, name, raising=False)
        else:
            monkeypatch.setattr(socket, name, value, raising=False)

    def refuse_socket(*args: object) -> object:
        raise AssertionError("no socket may be created without native identity")

    monkeypatch.setattr(socket, "socket", refuse_socket)
    with pytest.raises(_cutover.ControlError, match="identity is unavailable"):
        _cutover.source_data_owner(tmp_path / "serve.sock")
