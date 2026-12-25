"""Regression tests for GitCredentialSource's account-bound ``gh auth token`` fallback."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from credential_relay.sources.git_credential import GitCredentialSource


class _FakeProc:
    def __init__(self, returncode: int, stdout: bytes = b"", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self._stdout = stdout
        self._stderr = stderr

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        pass

    async def wait(self) -> int:
        return self.returncode


def test_github_credential_falls_back_to_account_bound_gh_auth_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProc:
        env = kwargs.get("env")
        calls.append((args, dict(env) if isinstance(env, dict) else None))
        if args[:3] == ("git", "credential", "fill"):
            return _FakeProc(128, b"", b"fatal: could not read Password: terminal prompts disabled\n")
        if args == ("gh", "auth", "token", "--hostname", "github.com", "--user", "corp_user"):
            return _FakeProc(0, b"tok-corp-123\n", b"")
        raise AssertionError(f"unexpected subprocess: {args!r}")

    monkeypatch.setenv("GH_TOKEN", "tok-ambient-personal")
    monkeypatch.setenv("GITHUB_TOKEN", "tok-ambient-personal")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    src = GitCredentialSource(github_username="corp_user")
    first = asyncio.run(
        src.resolve(
            "get",
            {"protocol": "https", "host": "github.com", "path": "example-org/plugin-repo.git"},
        )
    )
    assert first == (
        "protocol=https\nhost=github.com\nusername=corp_user\npassword=tok-corp-123\n\n"
    )
    assert len(calls) == 2
    gh_argv, gh_env = calls[1]
    assert gh_argv == ("gh", "auth", "token", "--hostname", "github.com", "--user", "corp_user")
    assert gh_env is not None
    assert "GH_TOKEN" not in gh_env and "GITHUB_TOKEN" not in gh_env

    # Second lookup for the same (protocol, host, username) hits cache without respawning.
    second = asyncio.run(
        src.resolve("get", {"protocol": "https", "host": "github.com", "username": "corp_user"})
    )
    assert second == first
    assert len(calls) == 2


def test_gh_auth_fallback_skipped_without_username_or_on_non_github_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProc:
        calls.append(args)
        if args[:3] == ("git", "credential", "fill"):
            return _FakeProc(128, b"", b"terminal prompts disabled\n")
        raise AssertionError(f"gh fallback must not run for {args!r}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    src = GitCredentialSource()

    # Unbound github.com request (no username) must fail closed for multi-account safety.
    assert asyncio.run(src.resolve("get", {"protocol": "https", "host": "github.com"})) is None
    # Non-GitHub host must never invoke gh auth token.
    assert asyncio.run(
        src.resolve(
            "get",
            {"protocol": "https", "host": "dev.azure.com", "username": "corp_user"},
        )
    ) is None
    assert len(calls) == 2


def test_gcm_success_does_not_invoke_gh_fallback_and_attrs_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeProc:
        calls.append(args)
        if args[:3] == ("git", "credential", "fill"):
            return _FakeProc(
                0,
                b"protocol=https\nhost=github.com\nusername=corp_user\npassword=gcm-secret\n\n",
            )
        raise AssertionError(f"gh fallback must not run when GCM succeeded: {args!r}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    src = GitCredentialSource(github_username="corp_user")
    # Preserve exact attribute set required by relay_runtime._source_state().
    assert set(vars(src)) == {
        "_cache_ttl", "_github_username", "_username_resolver", "_github_hosts",
        "_cache", "_inflight", "_lock",
    }
    res = asyncio.run(src.resolve("get", {"protocol": "https", "host": "github.com"}))
    assert res is not None and "password=gcm-secret" in res
    assert len(calls) == 1
