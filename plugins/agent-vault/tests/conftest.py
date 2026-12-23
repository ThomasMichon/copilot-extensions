"""Hermetic runtime selection for tests that exercise Vault client transports."""

from __future__ import annotations

import errno
import os
import socket
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NoReturn

import pytest

from agent_vault import cli, config, launch, rendezvous, service


@pytest.fixture
def hermetic_vault_ipc(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    # CI's checkout and pytest base can already exceed AF_UNIX's path limit.
    with tempfile.TemporaryDirectory(prefix="vault-test-", dir="/tmp" if os.name == "posix" else tmp_path) as directory:
        root = Path(directory).resolve()
        for name in ("home", "run", "tmp"):
            (root / name).mkdir(mode=0o700)
        default_socket = str(root / "legacy.sock")
        for name, value in {
            "HOME": root / "home", "USERPROFILE": root / "home",
            "XDG_RUNTIME_DIR": root / "run", "TMPDIR": root / "tmp",
            "TMP": root / "tmp", "TEMP": root / "tmp",
            "AGENT_VAULT_HOME": root / "home", "AGENT_VAULT_RUN_DIR": root / "run",
            "AGENT_VAULT_SOCKET": Path(default_socket), "AGENT_VAULT_WINDOWS_MOUNT": root / "no-windows",
            "AGENT_VAULT_PID": root / "vault.pid", "AGENT_VAULT_LOG": root / "vault.log",
        }.items():
            monkeypatch.setenv(name, str(value))
        monkeypatch.setenv(config.PIPE_ENV, rf"\\.\pipe\{root.name}")
        for name in (config.ENDPOINT_ENV, config.PINNED_CONTEXT_ENV, "AGENT_VAULT_WINDOWS_RUN_DIR"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(tempfile, "tempdir", str(root / "tmp"))
        monkeypatch.setattr(config, "DEFAULT_TCP_PORT", 0)
        for module in (cli, config, service):
            monkeypatch.setattr(module, "SOCKET_PATH", default_socket)

        def require_owned(address: Any) -> None:
            if not isinstance(address, (str, bytes)) or not Path(os.fsdecode(address)).resolve().is_relative_to(root):
                pytest.fail("fixture refused a Unix socket outside its private runtime directory")

        discover = cli._discover_endpoint
        probe = rendezvous.connect_probe
        send = cli._send_socket
        bind = socket.socket.bind
        connect = socket.socket.connect
        connect_ex = socket.socket.connect_ex
        test_listeners: dict[tuple[str, int], socket.socket] = {}

        def guarded_discover(*args: Any, **kwargs: Any) -> rendezvous.Endpoint | None:
            endpoint = discover(*args, **kwargs)
            if endpoint is not None and endpoint.transport == "unix":
                require_owned(endpoint.address)
            return endpoint

        def guarded_probe(endpoint: rendezvous.Endpoint, *, timeout: float = 0.5) -> bool:
            if endpoint.transport == "unix":
                require_owned(endpoint.address)
            return probe(endpoint, timeout=timeout)

        def guarded_send(request: dict[str, Any], timeout: float | None = 5.0,
                         path: str = default_socket) -> dict[str, Any] | None:
            require_owned(path)
            return send(request, timeout, path=path)

        def guarded_bind(sock: socket.socket, address: Any) -> None:
            if sock.family == getattr(socket, "AF_UNIX", None):
                require_owned(address)
            bind(sock, address)
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                host, port, *_ = sock.getsockname()
                test_listeners[(host, port)] = sock

        def allowed_address(sock: socket.socket, address: Any) -> bool:
            if sock.family == getattr(socket, "AF_UNIX", None):
                require_owned(address)
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                listener = test_listeners.get((address[0], address[1]))
                return listener is not None and listener.fileno() >= 0
            return True

        def guarded_connect(sock: socket.socket, address: Any) -> None:
            if not allowed_address(sock, address):
                raise ConnectionRefusedError(errno.ECONNREFUSED, "no test listener for this address")
            connect(sock, address)

        def guarded_connect_ex(sock: socket.socket, address: Any) -> int:
            if not allowed_address(sock, address):
                return errno.ECONNREFUSED
            return connect_ex(sock, address)

        def forbid_launch(*_args: Any, **_kwargs: Any) -> NoReturn:
            pytest.fail("fixture attempted to launch a real Vault service")

        monkeypatch.setattr(cli, "_discover_endpoint", guarded_discover)
        monkeypatch.setattr(cli, "_send_socket", guarded_send)
        monkeypatch.setattr(rendezvous, "connect_probe", guarded_probe)
        monkeypatch.setattr(service, "connect_probe", guarded_probe)
        monkeypatch.setattr(socket.socket, "bind", guarded_bind)
        monkeypatch.setattr(socket.socket, "connect", guarded_connect)
        monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
        monkeypatch.setattr(cli, "_start_service_systemd", forbid_launch)
        monkeypatch.setattr(launch, "request_interactive_owner", forbid_launch)
        monkeypatch.setattr(launch, "spawn_service", forbid_launch)
        yield root
