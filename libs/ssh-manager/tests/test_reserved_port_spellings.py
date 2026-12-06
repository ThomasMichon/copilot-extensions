"""Configured ``-R`` listeners are read as OpenSSH reads them."""

from __future__ import annotations

import random
import shutil
import socket
import subprocess
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

from ssh_manager.forward_ownership import owned_forward_args, reserved_remote_ports

_SERVICES = {"ssh": 22, "http": 80}


def _getservbyname(name: str, protocol: str = "tcp") -> int:
    assert protocol == "tcp"
    if name not in _SERVICES:
        raise OSError("service not found")
    return _SERVICES[name]


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "getservbyname", _getservbyname)


@pytest.mark.usefixtures("services")
@pytest.mark.parametrize(("forward", "reserved"), [
    ("-R000009857:127.0.0.1:22", {9857}),
    ("-R 127.0.0.1:0009857:localhost:22", {9857}),
    ("-R +9857:localhost:22", {9857}),
    ("-Rssh:127.0.0.1:22", {22}),
    ("-R [::1]:http:localhost:80", {80}),
    ("-R localhost:ssh:localhost:22", {22}),
    ("-R 98\\57:localhost:22", {9857}),
    ("-R 9857", {9857}),
    ("-R 9857:", {9857}),
    ("-R 9857:/far/target.sock", {9857}),
    ("-R localhost:9857:/far/target.sock", {9857}),
    ("-R /far/listen.sock:localhost:22", set()),
    ("-R /far/listen.sock:/far/target.sock", set()),
    ("-R 00000:localhost:22", set()),
    ("-L 9860:localhost:22", set()),
    ("-D 9861", set()),
])
def test_listener_spellings(forward: str, reserved: set[int]) -> None:
    assert reserved_remote_ports([forward]) == reserved
    for port in reserved:
        with pytest.raises(ValueError, match="reuses a far-side port reserved"):
            owned_forward_args("peer", [forward], [f"-R {port}:127.0.0.1:9857"])


@pytest.mark.usefixtures("services")
@pytest.mark.parametrize("forward", [
    "-R nosuchservice:localhost:22",
    "-R 70000:localhost:22",
    "-R -1:localhost:22",
    "-R ${FORWARD_PORT}:localhost:22",
    "-R 9857:localhost:22\\",
    "-R 1:2:3:4:5",
    "-R [::1]x:9857:localhost:22",
    "-R [::1:9857:localhost:22",
    "-R :localhost:22",
    "-R",
    "-R1:localhost:2 -R 9857:localhost:22",
    "-L1:localhost:2 -R 9857:localhost:22",
    "-o RemoteForward 9857 localhost:22",
    "-NR 9857:localhost:22",
])
def test_unreadable_listener_refuses_requests(forward: str) -> None:
    assert reserved_remote_ports([forward]) == set()
    assert owned_forward_args("peer", [forward], []) == []
    with pytest.raises(ValueError) as caught:
        owned_forward_args("peer", [forward], ["-R 20417:127.0.0.1:9857"])
    message = str(caught.value)
    assert "cannot be read" in message
    assert forward.split()[-1] not in message


_PIECES = (
    ":", "[", "]", "[::1]", "127.0.0.1", "localhost", "/", "/far.sock", "\\",
    "0", "00", "1", "22", "0022", "9857", "+9", "65535", "65536", "ssh", "http",
    "nosuchservice", "x",
)


# Plain forms every OpenSSH accepts, so the comparison always runs.
_KNOWN_VALID = (
    "9857:localhost:22", "127.0.0.1:9857:localhost:22", "0022:localhost:22",
    "9857", "/far.sock:localhost:22",
)


def _matches_openssh(spec: str, config: Path) -> bool:
    """Compare the listener read for ``spec`` with ``ssh -G``; False if refused."""
    result = subprocess.run(
        ["ssh", "-F", str(config), "-G", "-R", spec, "peer.invalid"],
        capture_output=True, text=True, timeout=10, check=False,
        **no_window_kwargs(),
    )
    if result.returncode != 0:
        return False
    listeners = [
        line.split()[1] for line in result.stdout.splitlines()
        if line.startswith("remoteforward ")
    ]
    assert len(listeners) == 1, spec
    listener = listeners[0]
    port = listener.rpartition(":")[2]
    expected = (
        set() if "/" in listener or not port.isdigit() or int(port) == 0
        else {int(port)}
    )
    assert reserved_remote_ports([f"-R{spec}"]) == expected, spec
    return True


@pytest.mark.skipif(shutil.which("ssh") is None, reason="needs an OpenSSH client")
def test_listener_matches_openssh(tmp_path: Path) -> None:
    """Whenever OpenSSH accepts a ``-R`` spec, its listener is the one read."""
    config = tmp_path / "ssh_config"
    config.write_text("", encoding="utf-8")
    for spec in _KNOWN_VALID:
        assert _matches_openssh(spec, config), spec
    rng = random.Random(20261206)
    for _ in range(300):
        _matches_openssh(
            "".join(rng.choice(_PIECES) for _ in range(rng.randrange(1, 8))), config,
        )
