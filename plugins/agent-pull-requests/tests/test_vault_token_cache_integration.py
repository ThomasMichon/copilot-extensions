"""Tests for ``agent-pull-requests`` integration with ``agent-vault token-cache``."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import protocol_ado_auth_cache as auth_cache
from agent_pull_requests.protocol_base import ResolvedToken


def test_get_or_mint_prefers_agent_vault_and_propagates_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_cache_dir = tmp_path / "apr-cache"
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.setenv(auth_cache.AAD_CACHE_DIR_ENV, str(local_cache_dir))
    monkeypatch.delenv(auth_cache.AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.delenv(auth_cache.AAD_VAULT_CACHE_DISABLE_ENV, raising=False)

    invocations: list[list[str]] = []
    valid_until = time.time() + 600.0

    def fake_which(name: str) -> str | None:
        if name == "agent-vault":
            return "/usr/bin/agent-vault"
        if name == "az":
            pytest.fail("must not invoke az when agent-vault token-cache succeeds")
        return None

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        invocations.append(argv)
        if argv[1:3] == ["token-cache", "get"]:
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({
                    "ok": True,
                    "access_token": "vault-shared-token",
                    "valid_until": valid_until,
                    "cached": True,
                }),
                stderr="",
            )
        if argv[1:3] == ["token-cache", "invalidate"]:
            return subprocess.CompletedProcess(argv, 0, stdout='{"ok":true,"removed":true}', stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unexpected")

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)

    # First call misses local cache, calls agent-vault token-cache get, and writes through locally.
    tok1 = auth_cache.get_or_mint_ado_aad_token("499b84ac-1321-427f-aa17-267ca6975798")
    assert tok1 == "vault-shared-token"
    assert len(invocations) == 1
    assert invocations[0][1:3] == ["token-cache", "get"]

    # Second call hits local write-through cache without even spawning agent-vault.
    tok2 = auth_cache.get_or_mint_ado_aad_token("499b84ac-1321-427f-aa17-267ca6975798")
    assert tok2 == "vault-shared-token"
    assert len(invocations) == 1

    # Auth rejection (HTTP 401) invalidates both local cache and agent-vault token-cache.
    auth_cache.invalidate_ado_aad_on_auth_rejection(
        401, "application/json", ResolvedToken(value="vault-shared-token", auth_kind="bearer"),
    )
    assert len(invocations) == 2
    assert invocations[1][1:3] == ["token-cache", "invalidate"]
    assert auth_cache.read_cached_ado_aad_token("499b84ac-1321-427f-aa17-267ca6975798") is None


def test_get_or_mint_falls_back_to_az_when_agent_vault_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_cache_dir = tmp_path / "apr-cache-fallback"
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.setenv(auth_cache.AAD_CACHE_DIR_ENV, str(local_cache_dir))
    monkeypatch.delenv(auth_cache.AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.delenv(auth_cache.AAD_VAULT_CACHE_DISABLE_ENV, raising=False)

    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/az" if name == "az" else None,
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({"accessToken": "direct-az-tok", "expires_on": int(time.time() + 1800)}),
            stderr="",
        ),
    )

    tok = auth_cache.get_or_mint_ado_aad_token("499b84ac-1321-427f-aa17-267ca6975798")
    assert tok == "direct-az-tok"
