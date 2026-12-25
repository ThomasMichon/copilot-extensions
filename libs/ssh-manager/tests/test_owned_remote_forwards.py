"""The one forward form a self-contained client owns, and the ports it reserves."""

from __future__ import annotations

import random

import pytest

from ssh_manager.forward_ownership import (
    owned_forward_args,
    owned_forward_port,
    reserved_remote_ports,
)


@pytest.mark.parametrize(("forward", "port"), [
    ("-R 20417:127.0.0.1:9857", 20417),
    ("-R 127.0.0.1:20417:127.0.0.1:9857", 20417),
    ("-R [::1]:20417:[::1]:9857", 20417),
    ("-R 20417:[::1]:9857", 20417),
    ("  -R   1:127.0.0.1:65535  ", 1),
    ("-R 65535:127.0.0.1:1", 65535),
])
def test_owned_forward_port(forward: str, port: int) -> None:
    assert owned_forward_port(forward) == port


@pytest.mark.parametrize("forward", [
    "-L 20417:127.0.0.1:9857",
    "-D 20417",
    "-D 1:",
    "-R 20417",
    "-R 0:127.0.0.1:9857",
    "-R 20417:127.0.0.1:0",
    "-R 65536:127.0.0.1:9857",
    "-R 20417:127.0.0.1:65536",
    "-R 020417:127.0.0.1:9857",
    "-R 20417:localhost:9857",
    "-R 20417:10.0.0.5:9857",
    "-R *:20417:127.0.0.1:9857",
    "-R 0.0.0.0:20417:127.0.0.1:9857",
    "-R localhost:20417:127.0.0.1:9857",
    "-R [::]:20417:127.0.0.1:9857",
    "-R ::1:20417:127.0.0.1:9857",
    "-R /run/far.sock:127.0.0.1:9857",
    "-R 20417:/run/near.sock",
    "-R 20417:127.0.0.1:9857:1",
    "-R :",
    "-R",
    "-R20417:127.0.0.1:9857",
    "-R 20417:127.0.0.1:9857 -R 20418:127.0.0.1:9858",
    "",
])
def test_unsupported_forwards_are_not_owned(forward: str) -> None:
    assert owned_forward_port(forward) is None
    with pytest.raises(ValueError, match="^Unsupported SSH forward specification; "):
        owned_forward_args("peer", [], [forward])


@pytest.mark.parametrize(("forwards", "reserved"), [
    (["-R 9857:localhost:9857"], {9857}),
    (["-R 127.0.0.1:9857:localhost:22"], {9857}),
    (["-R [::1]:9857:localhost:22", "-R9858:localhost:22"], {9857, 9858}),
    (["-R 9859"], {9859}),
    (["-R 0:localhost:22", "-R 70000:localhost:22"], set()),
    (["-R /run/far.sock:localhost:22", "-L 9860:localhost:22", "-D 9861"], set()),
    (["-R :", "-R", "-R [", "-R ]:"], set()),
])
def test_reserved_remote_ports(forwards: list[str], reserved: set[int]) -> None:
    assert reserved_remote_ports(forwards) == reserved


_PIECES = (
    "-R", "-L", "-D", " ", ":", "::", "[", "]", "[::1]", "127.0.0.1", "localhost",
    "*", "0", "1", "22", "9857", "20417", "65535", "65536", "99999", "/", "/run/a.sock",
    "%", "-", "\t", "x",
)


def test_forward_parsing_never_raises_anything_else() -> None:
    rng = random.Random(20261205)
    for _ in range(20000):
        text = "".join(rng.choice(_PIECES) for _ in range(rng.randrange(0, 10)))
        port = owned_forward_port(text)
        assert port is None or 1 <= port <= 65535
        assert all(1 <= held <= 65535 for held in reserved_remote_ports([text]))
        try:
            args = owned_forward_args("peer", [], [text])
        except ValueError:
            assert port is None
        else:
            assert port is not None
            assert args == text.split()
