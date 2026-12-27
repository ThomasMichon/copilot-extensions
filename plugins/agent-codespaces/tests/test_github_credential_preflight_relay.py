"""Regression tests for GitHub credential preflight parity with the serving Bridge relay."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock

import pytest

from agent_codespaces import auth_preflight
from agent_codespaces.auth_preflight import (
    GITHUB_CREDENTIAL_AMBIGUOUS,
    GITHUB_CREDENTIAL_UNAVAILABLE,
    GithubCredentialPreflight,
    emit_github_credential_doctor,
    github_credential_preflight,
)
from credential_relay.server import CredentialRelayServer, RelayPolicy


class _StubSource:
    def __init__(self, handler: Callable[[str, dict[str, str]], Awaitable[str | None]]) -> None:
        self._handler = handler

    @property
    def name(self) -> str:
        return "stub-git-credential"

    def supports(self, action: str, fields: dict[str, str]) -> bool:
        return action in ("get", "fill")

    async def resolve(
        self, action: str, fields: dict[str, str], *, timeout: float = 30.0,
    ) -> str | None:
        return await self._handler(action, fields)


@pytest.mark.asyncio
async def test_preflight_validates_live_serving_relay_and_reports_context(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen_fields: list[dict[str, str]] = []

    async def _resolve(_action: str, fields: dict[str, str]) -> str | None:
        seen_fields.append(dict(fields))
        return "protocol=https\nhost=github.com\nusername=corp_user\npassword=secret-value-never-printed\n\n"

    server = CredentialRelayServer(
        port=0,
        sources=[_StubSource(_resolve)],
        policy=RelayPolicy(allowed_hosts=["github.com"]),
    )
    await server.start()
    try:
        result = await github_credential_preflight(
            "corp_user", relay_port=server.port, gcm_accounts=[],
        )
    finally:
        await server.stop()

    assert result.ok is True
    assert result.source == "serving-relay"
    assert result.context == "serving-relay"
    assert result.account == "corp_user"
    assert result.to_dict()["context"] == "serving-relay"
    assert seen_fields == [{"protocol": "https", "host": "github.com", "username": "corp_user"}]

    emit_github_credential_doctor(result)
    out = capsys.readouterr().out
    assert "for 'corp_user'" in out
    assert "via serving-relay" in out
    assert "secret-value-never-printed" not in out


@pytest.mark.asyncio
async def test_preflight_fails_when_live_serving_relay_returns_quit_without_local_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _resolve(_action: str, _fields: dict[str, str]) -> str | None:
        return None  # CredentialRelayServer sends fail-fast quit=1

    # Even if an in-process GitCredentialSource would succeed, a live serving relay
    # returning quit=1 must fail preflight rather than producing a false positive.
    monkeypatch.setattr(
        auth_preflight,
        "GitCredentialSource",
        lambda **_kw: (_ for _ in ()).throw(AssertionError("must not fall back when live relay failed")),
    )

    server = CredentialRelayServer(
        port=0,
        sources=[_StubSource(_resolve)],
        policy=RelayPolicy(allowed_hosts=["github.com"]),
    )
    await server.start()
    try:
        result = await github_credential_preflight(
            "corp_user", relay_port=server.port, gcm_accounts=[],
        )
    finally:
        await server.stop()

    assert result.ok is False
    assert result.reason_code == GITHUB_CREDENTIAL_UNAVAILABLE
    assert result.source == "serving-relay"
    assert result.context == "serving-relay"
    assert result.account == "corp_user"
    assert "quit=1" in result.detail
    assert "restart agent-bridge" in result.remedy


@pytest.mark.asyncio
async def test_preflight_fails_on_serving_relay_identity_mismatch_without_leaking_secret() -> None:
    async def _resolve(_action: str, _fields: dict[str, str]) -> str | None:
        return "protocol=https\nhost=github.com\nusername=wrong_personal\npassword=top-secret-tok\n\n"

    server = CredentialRelayServer(
        port=0,
        sources=[_StubSource(_resolve)],
        policy=RelayPolicy(allowed_hosts=["github.com"]),
    )
    await server.start()
    try:
        result = await github_credential_preflight(
            "corp_user", relay_port=server.port, gcm_accounts=[],
        )
    finally:
        await server.stop()

    assert result.ok is False
    assert result.reason_code == GITHUB_CREDENTIAL_UNAVAILABLE
    assert result.context == "serving-relay"
    assert "wrong_personal" in result.detail
    assert "corp_user" in result.detail
    assert "top-secret-tok" not in result.detail
    assert "top-secret-tok" not in result.remedy


@pytest.mark.asyncio
async def test_preflight_rejects_legacy_serving_relay_without_username_cache_capability() -> None:
    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await reader.readuntil(b"\n\n")
            action = data.decode().splitlines()[0].strip()
            if action == "ping":
                writer.write(b"pong\n\n")
            elif action == "capabilities":
                # Older relay returns empty response for unknown capabilities action.
                writer.write(b"")
            else:
                raise AssertionError(f"must not query get on legacy relay: {action!r}")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    legacy_server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = legacy_server.sockets[0].getsockname()[1]
    try:
        result = await github_credential_preflight(
            "corp_user", relay_port=port, gcm_accounts=[],
        )
    finally:
        legacy_server.close()
        await legacy_server.wait_closed()

    assert result.ok is False
    assert result.reason_code == GITHUB_CREDENTIAL_UNAVAILABLE
    assert result.context == "serving-relay"
    assert "git-credential-username-cache" in result.detail
    assert "restart agent-bridge" in result.remedy


@pytest.mark.asyncio
async def test_preflight_reports_ambiguous_when_live_relay_fails_for_unbound_account() -> None:
    async def _resolve(_action: str, _fields: dict[str, str]) -> str | None:
        return None

    server = CredentialRelayServer(
        port=0,
        sources=[_StubSource(_resolve)],
        policy=RelayPolicy(allowed_hosts=["github.com"]),
    )
    await server.start()
    try:
        result = await github_credential_preflight(
            None,
            relay_port=server.port,
            gcm_accounts=["work_user", "personal_user"],
        )
    finally:
        await server.stop()

    assert result.ok is False
    assert result.reason_code == GITHUB_CREDENTIAL_AMBIGUOUS
    assert result.context == "serving-relay"


@pytest.mark.asyncio
async def test_preflight_falls_back_to_neutral_host_when_no_relay_is_listening(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # Reserve and immediately close an ephemeral loopback port so nothing listens on it.
    probe_srv = await asyncio.start_server(lambda _r, _w: None, "127.0.0.1", 0)
    closed_port = probe_srv.sockets[0].getsockname()[1]
    probe_srv.close()
    await probe_srv.wait_closed()

    fake_source = AsyncMock()
    fake_source.name = "git-credential"
    fake_source.resolve = AsyncMock(
        return_value="protocol=https\nhost=github.com\nusername=corp_user\npassword=tok\n\n",
    )
    monkeypatch.setattr(auth_preflight, "GitCredentialSource", lambda **_kw: fake_source)
    monkeypatch.setattr(auth_preflight, "_discover_serving_relay_port", lambda: closed_port)

    result = await github_credential_preflight("corp_user", gcm_accounts=[])
    assert result.ok is True
    assert result.source == "git-credential"
    assert result.context == "neutral-host"

    emit_github_credential_doctor(result)
    assert "via neutral-host" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_preflight_rejects_newline_in_bound_account_on_live_relay() -> None:
    async def _resolve(_action: str, _fields: dict[str, str]) -> str | None:
        raise AssertionError("relay must never be queried with malformed account name")

    server = CredentialRelayServer(
        port=0,
        sources=[_StubSource(_resolve)],
        policy=RelayPolicy(allowed_hosts=["github.com"]),
    )
    await server.start()
    try:
        result = await github_credential_preflight(
            "corp_user\nhost=evil.example", relay_port=server.port, gcm_accounts=[],
        )
    finally:
        await server.stop()

    assert result.ok is False
    assert result.reason_code == GITHUB_CREDENTIAL_UNAVAILABLE
    assert result.context == "serving-relay"
    assert "invalid whitespace" in result.detail


def test_emit_doctor_failure_includes_context(capsys: pytest.CaptureFixture[str]) -> None:
    emit_github_credential_doctor(
        GithubCredentialPreflight(
            ok=False,
            reason_code=GITHUB_CREDENTIAL_UNAVAILABLE,
            detail="relay returned quit=1",
            remedy="sign in",
            source="serving-relay",
            account="corp_user",
            context="serving-relay",
        ),
    )
    err = capsys.readouterr().err
    assert "(serving-relay)" in err
    assert "relay returned quit=1" in err


@pytest.mark.asyncio
async def test_preflight_rejects_unterminated_serving_relay_response_on_premature_eof() -> None:
    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await reader.readuntil(b"\n\n")
            action = data.decode().splitlines()[0].strip()
            if action == "ping":
                writer.write(b"pong\n\n")
            elif action == "capabilities":
                writer.write(b"capabilities=git-credential-username-cache\n\n")
            elif action == "get":
                # Premature EOF without blank-line terminator; password may be truncated.
                writer.write(b"protocol=https\nhost=github.com\nusername=corp_user\npassword=trunc")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        result = await github_credential_preflight(
            "corp_user", relay_port=port, gcm_accounts=[],
        )
    finally:
        server.close()
        await server.wait_closed()

    assert result.ok is False
    assert result.reason_code == GITHUB_CREDENTIAL_UNAVAILABLE
    assert result.context == "serving-relay"
    assert "trunc" not in result.detail


@pytest.mark.asyncio
async def test_preflight_rejects_oversized_unterminated_serving_relay_response() -> None:
    from agent_codespaces._relay_credential_probe import MAX_RELAY_RESPONSE_BYTES

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            data = await reader.readuntil(b"\n\n")
            action = data.decode().splitlines()[0].strip()
            if action == "ping":
                writer.write(b"pong\n\n")
            elif action == "capabilities":
                writer.write(b"capabilities=git-credential-username-cache\n\n")
            elif action == "get":
                payload = (
                    b"protocol=https\nhost=github.com\nusername=corp_user\npassword="
                    + (b"x" * (MAX_RELAY_RESPONSE_BYTES + 128))
                )
                writer.write(payload)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        result = await github_credential_preflight(
            "corp_user", relay_port=port, gcm_accounts=[],
        )
    finally:
        server.close()
        await server.wait_closed()

    assert result.ok is False
    assert result.reason_code == GITHUB_CREDENTIAL_UNAVAILABLE
    assert result.context == "serving-relay"
