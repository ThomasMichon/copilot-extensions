"""A configured credential source that yields nothing must fail fast and recover.

Covers the failure reason recorded on injectors, the short negative cache that
keeps a failing source from being re-run per request, and the HTTP transport's
refusal to send an unauthenticated request when auth is configured.
"""
from __future__ import annotations

import sys
from typing import Any

import pytest

from agent_mcp.auth import GitCredentialInjector, build_injector
from agent_mcp.auth import base as auth_base
from agent_mcp.auth.base import TokenInjector
from agent_mcp.config import BridgeConfig, parse_config
from agent_mcp.transports.http import HttpTransport

_URL = "https://mcp.example/o"


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _cfg(auth: dict[str, Any], *, stdio: bool = False) -> BridgeConfig:
    server: dict[str, Any] = (
        {"type": "stdio", "command": "npx"} if stdio else {"type": "http", "url": _URL}
    )
    return parse_config({"server": server, "auth": auth})


def _token_injector(auth: dict[str, Any], *, stdio: bool = True) -> TokenInjector:
    inj = build_injector(_cfg(auth, stdio=stdio))
    assert isinstance(inj, TokenInjector)
    return inj


class _CountingAcquire:
    def __init__(self, inj: TokenInjector, result: str | None, reason: str | None = None) -> None:
        self.calls = 0
        self._inj = inj
        self._result = result
        self._reason = reason

    async def __call__(self) -> str | None:
        self.calls += 1
        if self._reason is not None:
            self._inj.last_failure = self._reason
        return self._result


class _GitSource:
    def __init__(self, responses: list[str]) -> None:
        self.calls = 0
        self._responses = responses

    async def resolve(self, action: str, fields: dict[str, str], *,
                      timeout: float = 30.0) -> str:
        self.calls += 1
        return self._responses[min(self.calls, len(self._responses)) - 1]


def _git_injector(responses: list[str], auth: dict[str, Any] | None = None,
                  ) -> tuple[GitCredentialInjector, _GitSource]:
    inj = build_injector(_cfg(auth or {"kind": "git-credential"}))
    assert isinstance(inj, GitCredentialInjector)
    source = _GitSource(responses)
    inj._source = source  # type: ignore[assignment]  # duck-typed test double
    return inj, source


async def test_command_failure_records_reason_without_stderr() -> None:
    inj = _token_injector({
        "kind": "command", "target_env": "API_KEY",
        "command": _py("import sys; sys.stderr.write('do-not-leak'); sys.exit(3)"),
    })
    assert await inj.child_env() == {}
    assert inj.last_failure is not None
    assert inj.last_failure.startswith("auth command failed (exit 3): ")
    assert "do-not-leak" not in inj.last_failure


async def test_failed_acquisition_is_negatively_cached_until_invalidate(
        monkeypatch: pytest.MonkeyPatch) -> None:
    inj = _token_injector({"kind": "command", "command": _py("import sys; sys.exit(3)")})
    acquire = _CountingAcquire(inj, None, "boom")
    monkeypatch.setattr(inj, "_acquire", acquire)
    assert await inj.headers() == {}
    assert await inj.headers() == {}
    assert acquire.calls == 1  # recent failure: source not re-run per request
    assert inj.last_failure == "boom"
    await inj.invalidate()  # e.g. a 401 retry or an explicit refresh
    assert await inj.headers() == {}
    assert acquire.calls == 2


async def test_empty_token_retried_after_negative_window(
        monkeypatch: pytest.MonkeyPatch) -> None:
    inj = _token_injector({"kind": "command", "command": _py("import sys; sys.exit(3)")})
    acquire = _CountingAcquire(inj, "")
    monkeypatch.setattr(inj, "_acquire", acquire)
    assert await inj.headers() == {}
    monkeypatch.setattr(auth_base, "NEGATIVE_CACHE_SECONDS", 0.0)
    assert await inj.headers() == {}
    assert acquire.calls == 2  # retried after the window, not stuck on ""


async def test_negative_cache_skipped_when_caching_disabled(
        monkeypatch: pytest.MonkeyPatch) -> None:
    inj = _token_injector({
        "kind": "command", "command": _py("import sys; sys.exit(3)"),
        "cache": {"scope": "none"},
    })
    acquire = _CountingAcquire(inj, None)
    monkeypatch.setattr(inj, "_acquire", acquire)
    await inj.headers()
    await inj.headers()
    assert acquire.calls == 2
    assert inj.last_failure == "'command' credential source returned no token"


async def test_success_after_failure_clears_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLAKY_TOK", raising=False)
    inj = _token_injector({"kind": "env", "source_env": "FLAKY_TOK"}, stdio=False)
    assert await inj.headers() == {}
    assert inj.last_failure == "environment variable FLAKY_TOK is not set"
    monkeypatch.setenv("FLAKY_TOK", "ok")
    await inj.invalidate()
    assert await inj.headers() == {"Authorization": "Bearer ok"}
    assert inj.last_failure is None


async def test_git_credential_failure_recovers_after_negative_window(
        monkeypatch: pytest.MonkeyPatch) -> None:
    inj, source = _git_injector(["protocol=https\n", "username=u\npassword=p\n"])
    assert await inj.headers() == {}
    assert inj.last_failure == "git credential returned no secret for host mcp.example"
    assert await inj.headers() == {}
    assert source.calls == 1  # failure remembered briefly, not re-run per request
    monkeypatch.setattr(auth_base, "NEGATIVE_CACHE_SECONDS", 0.0)
    assert await inj.headers() == {"Authorization": "Basic dTpw"}
    assert inj.last_failure is None
    assert await inj.headers() == {"Authorization": "Basic dTpw"}
    assert source.calls == 2  # the recovered credential is cached


async def test_git_credential_failure_cleared_by_invalidate() -> None:
    inj, source = _git_injector(["", "username=u\npassword=p\n"])
    assert await inj.headers() == {}
    await inj.invalidate()
    assert await inj.headers() == {"Authorization": "Basic dTpw"}
    assert source.calls == 2


async def test_git_credential_negative_cache_skipped_when_caching_disabled() -> None:
    inj, source = _git_injector([""], {"kind": "git-credential", "cache": {"scope": "none"}})
    assert await inj.headers() == {}
    assert await inj.headers() == {}
    assert source.calls == 2


async def test_configured_auth_failure_is_not_sent_anonymously() -> None:
    cfg = _cfg({"kind": "command", "command": _py("import sys; sys.exit(2)"), "parse": "raw"})
    t = HttpTransport(cfg, build_injector(cfg))
    received: list[dict[str, Any]] = []
    t.on_message(received.append)
    posts: list[dict[str, str]] = []

    def post(headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str], str]:
        posts.append(headers)
        return 401, {}, ""

    t._post = post  # type: ignore[method-assign]
    await t.send({"jsonrpc": "2.0", "id": 3, "method": "initialize"})
    await t.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert posts == []  # no anonymous request reaches upstream
    assert len(received) == 1
    assert received[0]["id"] == 3
    assert received[0]["error"]["message"].startswith(
        "credential unavailable for 'command' auth: auth command failed (exit 2): "
    )
