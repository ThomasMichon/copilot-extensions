"""Bearer-token source precedence for ``agent-bridge acp-connect``.

``--token`` wins, even when explicitly empty; ``--no-token`` disables every fallback, including the
spawning bridge's ``AGENT_BRIDGE_ACP_CONNECT_TOKEN``; the environment variable
is consumed whichever source wins.
"""

from __future__ import annotations

import asyncio
import os
from argparse import Namespace

import pytest

from agent_bridge import acp_connect, config
from agent_bridge.acp_connect import ACP_CONNECT_TOKEN_ENV


@pytest.fixture(autouse=True)
def _machine_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "load_or_create_auth_token", lambda: "machine-token")


@pytest.mark.parametrize(
    ("token", "no_token", "env_token", "expected"),
    [
        ("cli-token", False, "env-token", "cli-token"),
        ("cli-token", True, "env-token", "cli-token"),
        (None, True, "env-token", None),
        (None, True, None, None),
        (None, False, "env-token", "env-token"),
        (None, False, None, "machine-token"),
        # An explicit empty --token (an expanded empty variable) sends nothing
        # and must never fall back to an unrelated environment or machine token.
        ("", False, "env-token", None),
        ("", False, None, None),
    ],
)
def test_token_precedence_and_env_consumption(
    monkeypatch: pytest.MonkeyPatch,
    token: str | None,
    no_token: bool,
    env_token: str | None,
    expected: str | None,
) -> None:
    if env_token is None:
        monkeypatch.delenv(ACP_CONNECT_TOKEN_ENV, raising=False)
    else:
        monkeypatch.setenv(ACP_CONNECT_TOKEN_ENV, env_token)

    resolved = acp_connect.resolve_token(Namespace(token=token, no_token=no_token))

    assert resolved == expected
    assert ACP_CONNECT_TOKEN_ENV not in os.environ


class _Writer:
    def __init__(self) -> None:
        self.data = b""

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        return None


def test_no_token_sends_neither_header_nor_subprotocol(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ACP_CONNECT_TOKEN_ENV, "env-token")
    relayed: list[str | None] = []

    async def relay(url: str, token: str | None) -> int:
        relayed.append(token)
        return 0

    monkeypatch.setattr(acp_connect, "_relay", relay)
    with pytest.raises(SystemExit):
        acp_connect.cmd_acp_connect(
            Namespace(url="ws://127.0.0.1:1/acp/a", token=None, no_token=True),
        )
    assert relayed == [None]
    assert ACP_CONNECT_TOKEN_ENV not in os.environ

    writer = _Writer()

    async def handshake() -> None:
        reader = asyncio.StreamReader()
        reader.feed_eof()
        with pytest.raises(Exception):
            await acp_connect._handshake(reader, writer, "127.0.0.1", 1, "/acp/a", relayed[0])  # type: ignore[arg-type]

    asyncio.run(handshake())
    request = writer.data.decode("latin-1")
    assert request.startswith("GET /acp/a")
    assert "env-token" not in request
    assert "authorization" not in request.lower()
    assert "bearer." not in request


@pytest.mark.parametrize(
    ("target_env", "expected"),
    [({}, None), ({ACP_CONNECT_TOKEN_ENV: "explicit"}, "explicit")],
)
def test_command_launch_never_forwards_an_ambient_relay_token(
    monkeypatch: pytest.MonkeyPatch, target_env: dict[str, str], expected: str | None,
) -> None:
    from agent_bridge import elevated, hosting_policy
    from agent_bridge.transport import SpawnTarget, prepare_command_launch

    async def admit(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(hosting_policy, "require_target_hosting", admit)
    monkeypatch.setattr(elevated, "relay_agent_for", lambda _cmd: None)
    monkeypatch.setenv(ACP_CONNECT_TOKEN_ENV, "ambient-token")
    target = SpawnTarget(type="command", spawn_command=["python", "-c", "pass"], env=dict(target_env))

    _args, env = asyncio.run(prepare_command_launch(target))

    assert env.get(ACP_CONNECT_TOKEN_ENV) == expected
