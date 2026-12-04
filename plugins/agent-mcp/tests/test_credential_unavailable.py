"""A configured credential source that yields nothing must fail fast and recover.

Covers the failure reason recorded on injectors, the short negative cache that
keeps a failing source from being re-run per request, and the HTTP transport's
refusal to send an unauthenticated request when auth is configured.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent_mcp.auth import GitCredentialInjector, build_injector
from agent_mcp.auth import base as auth_base
from agent_mcp.auth.base import TokenInjector
from agent_mcp.auth.injectors import CommandInjector
from agent_mcp.client import OneShotSession, UpstreamError, result_text
from agent_mcp.config import BridgeConfig, parse_config
from agent_mcp.serve import WarmPool
from agent_mcp.session import BridgeSession
from agent_mcp.transports.cli import CliTransport
from agent_mcp.transports.http import HttpTransport

_URL = "https://mcp.example/o"


def _py(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def _cfg(auth: dict[str, Any], *, stdio: bool = False) -> BridgeConfig:
    server: dict[str, Any] = (
        {"type": "stdio", "command": "npx"} if stdio else {"type": "http", "url": _URL}
    )
    return parse_config({"server": server, "auth": auth})


def _hung_helper(marker: Path) -> list[str]:
    """An auth command that records its pid in ``marker`` and then hangs."""
    return _py(
        "import os, time\n"
        f"with open({str(marker)!r}, 'a') as f: f.write(str(os.getpid()) + '\\n')\n"
        "time.sleep(60)\n"
    )


def _failing_helper(marker: Path) -> list[str]:
    """An auth command that records its pid in ``marker`` and exits non-zero."""
    return _py(
        "import os, sys\n"
        f"with open({str(marker)!r}, 'a') as f: f.write(str(os.getpid()) + '\\n')\n"
        "sys.exit(2)\n"
    )


def _helper_pids(marker: Path) -> list[int]:
    return [int(line) for line in marker.read_text().split()] if marker.exists() else []


def _assert_reaped(pids: list[int]) -> None:
    if sys.platform == "win32":
        return  # no signal-0 liveness probe; the POSIX run covers the reap
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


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
    assert inj.last_failure == "auth command failed (exit 3)"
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


async def test_git_credential_raising_helper_is_negatively_cached() -> None:
    inj, source = _git_injector([])

    async def denied(action: str, fields: dict[str, str], *, timeout: float = 30.0) -> str:
        source.calls += 1
        raise PermissionError(13, "Permission denied", "/private/git-helper")

    source.resolve = denied  # type: ignore[method-assign]
    with pytest.raises(PermissionError):
        await inj.headers()
    assert inj.last_failure == ("git credential lookup for host mcp.example failed: "
                                "credential source raised PermissionError: Permission denied")
    assert await inj.headers() == {}  # cooling down: the helper is not re-run
    assert source.calls == 1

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
        "credential unavailable for 'command' auth: auth command failed (exit 2)"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shebang helper")
@pytest.mark.parametrize(("body", "reason"), [
    ("exit 2", "auth command failed (exit 2)"),
    ("exit 0", "auth command returned no token"),
    ("exec sleep 60", "auth command timed out (1s)"),
    (None, "auth command not found on PATH"),
])
async def test_command_failure_reply_never_discloses_helper_path(
        tmp_path: Path, body: str | None, reason: str) -> None:
    private = tmp_path / "private-account-dir"
    private.mkdir()
    helper = private / "mint-helper"
    if body is not None:
        helper.write_text(f"#!/bin/sh\n{body}\n")
        helper.chmod(0o755)
    cfg = parse_config({
        "server": {"type": "http", "url": _URL},
        "auth": {"kind": "command", "command": [str(helper)], "parse": "raw"},
        "timeout": 1,
    })
    t = HttpTransport(cfg, build_injector(cfg))
    received: list[dict[str, Any]] = []
    t.on_message(received.append)
    await t.send({"jsonrpc": "2.0", "id": 9, "method": "initialize"})
    assert len(received) == 1
    message = received[0]["error"]["message"]
    assert message.startswith(f"credential unavailable for 'command' auth: {reason}")
    assert "private-account-dir" not in message
    assert str(tmp_path) not in message


async def test_hung_source_fails_as_credential_error_within_equal_request_deadline(
        tmp_path: Path) -> None:
    # The command source's own timeout defaults to cfg.timeout, the same bound
    # the one-shot request uses. Credentials are primed before that request
    # deadline starts, so the source times out under its own bound and is
    # reported (and negatively cached) as a credential failure -- not a generic
    # upstream timeout that re-runs the hung helper on the next request.
    marker = tmp_path / "runs"
    cfg = parse_config({
        # modern: no handshake request inside __aenter__
        "server": {"type": "http", "url": _URL, "protocol": "modern"},
        "auth": {"kind": "command", "command": _hung_helper(marker), "parse": "raw"},
        "timeout": 1,
    })
    t = HttpTransport(cfg, build_injector(cfg))
    posts: list[dict[str, str]] = []

    def post(headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str], str]:
        posts.append(headers)
        return 500, {}, ""

    t._post = post  # type: ignore[method-assign]
    async with OneShotSession(cfg, transport=t) as sess:
        for request_id in (1, 2):
            with pytest.raises(UpstreamError) as raised:
                await sess._request(
                    {"jsonrpc": "2.0", "id": request_id, "method": "tools/list"})
            message = str(raised.value)
            assert "did not respond within" not in message
            assert message.startswith("tools/list: credential unavailable for 'command' "
                                      "auth: auth command timed out (1s)")
    assert posts == []  # never sent anonymously
    pids = _helper_pids(marker)
    assert len(pids) == 1  # the second request used the negative cache
    _assert_reaped(pids)


@pytest.mark.parametrize("warm", [True, False])
async def test_request_queued_behind_busy_transport_fails_within_its_deadline(
        tmp_path: Path, warm: bool) -> None:
    # Another request holds the transport's single-flight lock (e.g. a slow
    # send). Waiting for it is not credential acquisition, so it must count
    # against this request's own deadline instead of blocking before it: a
    # warm request skips the priming lock, and a cold one bounds admission.
    marker = tmp_path / "runs"
    cfg = parse_config({
        "server": {"type": "http", "url": _URL, "protocol": "modern"},
        "auth": {"kind": "command", "command": _failing_helper(marker), "parse": "raw"},
        "timeout": 1,
    })
    inj = build_injector(cfg)
    assert isinstance(inj, TokenInjector)
    if warm:
        inj._cached = "tok"
    t = HttpTransport(cfg, inj)
    async with OneShotSession(cfg, transport=t) as sess:
        await t._lock.acquire()
        try:
            with pytest.raises(UpstreamError, match=r"^tools/list: upstream did not "
                                                    r"respond within 1"):
                await asyncio.wait_for(
                    sess._request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}), 5)
        finally:
            t._lock.release()
    assert not t._lock.locked()
    assert _helper_pids(marker) == []  # never started acquisition while queued


async def test_modern_list_tools_raises_credential_failure_instead_of_empty_catalog(
        tmp_path: Path) -> None:
    # Modern protocol skips the handshake, so tools/list is the first request
    # that needs credentials. Its local credential error must surface as the
    # cause, not end pagination as "upstream advertised no tools".
    marker = tmp_path / "runs"
    cfg = parse_config({
        "server": {"type": "http", "url": _URL, "protocol": "modern"},
        "auth": {"kind": "command", "command": _failing_helper(marker), "parse": "raw"},
    })
    t = HttpTransport(cfg, build_injector(cfg))
    posts: list[dict[str, str]] = []

    def post(headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str], str]:
        posts.append(headers)
        return 500, {}, ""

    t._post = post  # type: ignore[method-assign]
    async with OneShotSession(cfg, transport=t) as sess:
        with pytest.raises(UpstreamError, match=(
                r"^tools/list: credential unavailable for 'command' auth: "
                r"auth command failed \(exit 2\)")) as raised:
            await sess.list_tools()
    assert raised.value.data == {"agentMcp": "credential-unavailable"}
    assert posts == []  # never sent anonymously
    assert len(_helper_pids(marker)) == 1


@pytest.mark.parametrize("scope", ["memory", "shared"])
async def test_warm_prime_skips_entra_identity_probes(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scope: str) -> None:
    # One-shot requests prime before every send. Once a token is cached, the
    # send-time headers() path runs the bound-identity checks, so priming again
    # must not add its own pair of ``az account show`` subprocesses.
    from agent_mcp.auth import identity
    from agent_mcp.auth.injectors import EntraInjector

    monkeypatch.setenv("AGENT_MCP_HOME", str(tmp_path))
    probes: list[list[str]] = []
    account = {"user": {"name": "alpha", "type": "user"}, "tenantId": "tenant",
               "id": "subscription", "environmentName": "AzureCloud"}

    async def azure_json(args: list[str], *, timeout: float) -> object:
        probes.append(args[:2])
        return account if args[:2] == ["account", "show"] else {"accessToken": "tok"}

    monkeypatch.setattr(identity, "azure_json", azure_json)
    spec = _cfg({"kind": "entra", "resource": "resource", "tenant": "tenant",
                 "format": "{token}", "cache": {"scope": scope, "key": "k", "ttl": 600}}).auth
    spec.identity_context = await identity.resolve_entra_identity(spec, timeout=1)
    inj = EntraInjector(spec)
    await inj.prime()
    assert await inj.headers() == {"Authorization": "tok"}

    probes.clear()
    await inj.prime()
    assert probes == []  # warm: nothing to prime
    assert await inj.headers() == {"Authorization": "tok"}
    assert probes == [["account", "show"], ["account", "show"]]


async def test_cancelled_acquisition_is_negatively_cached_and_reaped(tmp_path: Path) -> None:
    marker = tmp_path / "runs"
    inj = _token_injector({"kind": "command", "command": _hung_helper(marker)})
    task = asyncio.create_task(inj.headers())
    for _ in range(200):
        if _helper_pids(marker):
            break
        await asyncio.sleep(0.05)
    assert _helper_pids(marker), "auth helper never started"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inj.last_failure is not None
    assert inj.last_failure == "auth command cancelled before completing"
    assert await inj.headers() == {}  # negative cache: helper not re-run
    pids = _helper_pids(marker)
    assert len(pids) == 1
    _assert_reaped(pids)


async def test_warm_pool_open_retry_keeps_credential_cooldown(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Default (auto) protocol: the handshake needs credentials, so a missing
    # credential fails the warm-pool open itself. A retry within the cooldown
    # must reuse the failed open's injector rather than re-run the source.
    marker = tmp_path / "runs"
    cfg = _cfg({"kind": "command", "command": _failing_helper(marker), "parse": "raw"})
    posts: list[dict[str, str]] = []

    def post(self: HttpTransport, headers: dict[str, str],
             body: bytes) -> tuple[int, dict[str, str], str]:
        posts.append(headers)
        return 500, {}, ""

    monkeypatch.setattr(HttpTransport, "_post", post)
    pool = WarmPool()
    try:
        for _ in range(2):
            with pytest.raises(UpstreamError, match="credential unavailable for 'command' auth"):
                await pool.call("bridge", cfg, "any_tool", {})
    finally:
        await pool.close_all()
    assert posts == []  # never sent anonymously
    assert len(_helper_pids(marker)) == 1  # second open used the negative cache


async def test_cli_requests_skip_credential_priming(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # CLI discovery and catalog are answered locally, and a tool spawn falls
    # back to the ambient environment when acquisition raises -- so one-shot
    # requests must not prime (and fail on) CLI credentials up front.
    mcp = {
        "name": "whoami",
        "description": "echo the injected token",
        "inputSchema": {"type": "object", "properties": {}},
        "invoke": {"command": sys.executable,
                   "args": ["-c", "import os, sys; sys.stdout.write(os.environ['MY_TOKEN'])"]},
    }
    (tmp_path / "whoami.md").write_text(
        "---\n" + yaml.safe_dump({"mcp": mcp}) + "---\n", encoding="utf-8")
    cfg = parse_config({
        "server": {"type": "cli", "tools_from": ["whoami.md"]},
        "auth": {"kind": "command", "command": _py("print('tok')"), "parse": "raw",
                 "target_env": "MY_TOKEN"},
    }, source_path=tmp_path / "bridge.yaml")
    inj = build_injector(cfg)
    assert isinstance(inj, TokenInjector)
    attempts: list[int] = []

    async def denied() -> str | None:
        attempts.append(1)
        raise PermissionError("vault socket denied")

    monkeypatch.setattr(inj, "_acquire", denied)
    monkeypatch.setenv("MY_TOKEN", "ambient")
    async with OneShotSession(cfg, transport=CliTransport(cfg, inj)) as sess:
        assert [t["name"] for t in await sess.list_tools()] == ["whoami"]
        assert attempts == []  # discovery + catalog never touched credentials
        result = await sess.call_tool("whoami", {})
    assert result_text(result) == "ambient"
    assert attempts == [1]  # only the spawn tried, then fell back


async def test_raising_source_reports_sanitized_cause_and_cools_down(
        monkeypatch: pytest.MonkeyPatch) -> None:
    # A credential command that cannot start (e.g. not executable) raises
    # instead of returning nothing. Its first failure must read exactly like the
    # negatively cached retry -- the tagged, sanitized cause, never the
    # exception text naming the command path -- and the retry must not re-run it.
    attempts: list[int] = []

    async def denied(self: CommandInjector) -> str | None:
        attempts.append(1)
        raise PermissionError(13, "Permission denied", "/private/mint-token")

    monkeypatch.setattr(CommandInjector, "_acquire", denied)
    cfg = _cfg({"kind": "command", "command": ["/private/mint-token"], "parse": "raw"})
    posts: list[dict[str, str]] = []

    def post(self: HttpTransport, headers: dict[str, str],
             body: bytes) -> tuple[int, dict[str, str], str]:
        posts.append(headers)
        return 500, {}, ""

    monkeypatch.setattr(HttpTransport, "_post", post)
    pool = WarmPool()
    messages: list[str] = []
    try:
        for _ in range(2):
            with pytest.raises(UpstreamError) as raised:
                await pool.call("bridge", cfg, "any_tool", {})
            assert raised.value.data == {"agentMcp": "credential-unavailable"}
            messages.append(str(raised.value))
    finally:
        await pool.close_all()
    assert messages[0] == messages[1]
    assert messages[0].endswith("credential unavailable for 'command' auth: "
                                "credential source raised PermissionError: Permission denied")
    assert "/private/mint-token" not in messages[0]
    assert posts == []  # never sent anonymously
    assert attempts == [1]  # the retry used the negative cache


async def test_long_lived_code_mode_catalog_reports_credential_failure() -> None:
    # A long-lived bridge's code-mode decorator fetches the catalog itself. The
    # transport's refusal to send without its credential must reach the client
    # as that tagged error, not as an empty API interface.
    cfg = parse_config({
        "server": {"type": "http", "url": _URL, "protocol": "modern"},
        "auth": {"kind": "command", "command": _py("import sys; sys.exit(2)"), "parse": "raw"},
        "decorators": [{"type": "code-mode"}],
    })
    t = HttpTransport(cfg, build_injector(cfg))
    posts: list[dict[str, str]] = []

    def post(headers: dict[str, str], body: bytes) -> tuple[int, dict[str, str], str]:
        posts.append(headers)
        return 500, {}, ""

    t._post = post  # type: ignore[method-assign]
    sent: list[dict[str, Any]] = []
    session = BridgeSession(cfg, sent.append, transport=t)
    await session.start()
    try:
        await session.submit({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                              "params": {"name": "code_apis", "arguments": {}}})
    finally:
        await session.aclose()
    assert posts == []  # never sent anonymously
    assert [m.get("id") for m in sent] == [7]
    assert "result" not in sent[0]
    assert sent[0]["error"]["data"] == {"agentMcp": "credential-unavailable"}
    assert sent[0]["error"]["message"].startswith(
        "credential unavailable for 'command' auth: auth command failed (exit 2)")
