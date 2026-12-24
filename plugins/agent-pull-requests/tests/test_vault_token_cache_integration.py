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


def test_vault_revision_fast_path_skips_subprocess_and_misses_on_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_cache_dir = tmp_path / "apr-cache"
    vault_dir = tmp_path / "vault-cache"
    vault_dir.mkdir()
    rev_file = vault_dir / "tok-testkey.rev"
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.setenv(auth_cache.AAD_CACHE_DIR_ENV, str(local_cache_dir))
    monkeypatch.delenv(auth_cache.AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.delenv(auth_cache.AAD_VAULT_CACHE_DISABLE_ENV, raising=False)

    resource = "499b84ac-1321-427f-aa17-267ca6975798"
    invocations: list[list[str]] = []
    valid_until = time.time() + 600.0
    vault_responses = [
        {
            "ok": True,
            "access_token": "vault-tok-1",
            "valid_until": valid_until,
            "rev": 0,
            "rev_path": str(rev_file),
        },
        {
            "ok": True,
            "access_token": "vault-tok-2",
            "valid_until": valid_until,
            "rev": 1,
            "rev_path": str(rev_file),
        },
    ]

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
                argv, 0, stdout=json.dumps(vault_responses.pop(0)), stderr="",
            )
        if argv[1:3] == ["token-cache", "invalidate"]:
            rev_file.write_text("2", encoding="utf-8")
            return subprocess.CompletedProcess(
                argv, 0, stdout='{"ok":true,"removed":true}', stderr="",
            )
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="unexpected")

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)

    # Pre-existing untagged stale local fallback file must NOT bypass Vault.
    auth_cache.write_cached_ado_aad_token(resource, "stale-local-token", valid_until)
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "vault-tok-1"
    assert len(invocations) == 1
    assert invocations[0][1:3] == ["token-cache", "get"]

    # Second warm lookup (same process) validates .rev directly with ZERO subprocess spawns.
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "vault-tok-1"
    assert len(invocations) == 1

    # Third warm lookup (simulated new process after clearing in-process cache) also makes ZERO
    # agent-vault subprocess calls while .rev remains unchanged (absent == rev 0).
    auth_cache._VAULT_MEM_CACHE.clear()
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "vault-tok-1"
    assert len(invocations) == 1

    # Another process invalidates via Vault (bumping .rev to 1) -> immediate miss & re-query!
    rev_file.write_text("1", encoding="utf-8")
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "vault-tok-2"
    assert len(invocations) == 2
    assert invocations[1][1:3] == ["token-cache", "get"]

    # Warm lookup at rev 1 hits fast path with zero subprocess calls.
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "vault-tok-2"
    assert len(invocations) == 2

    # Auth rejection (HTTP 401) invalidates both local cache and agent-vault token-cache.
    auth_cache.invalidate_ado_aad_on_auth_rejection(
        401, "application/json", ResolvedToken(value="vault-tok-2", auth_kind="bearer"),
    )
    assert len(invocations) == 3
    assert invocations[2][1:3] == ["token-cache", "invalidate"]
    assert auth_cache.read_cached_ado_aad_token(resource) is None


def test_unpublished_vault_response_without_rev_is_not_cached_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_cache_dir = tmp_path / "apr-cache-unpub"
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.setenv(auth_cache.AAD_CACHE_DIR_ENV, str(local_cache_dir))
    monkeypatch.delenv(auth_cache.AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.delenv(auth_cache.AAD_VAULT_CACHE_DISABLE_ENV, raising=False)

    resource = "499b84ac-1321-427f-aa17-267ca6975798"
    calls = 0
    valid_until = time.time() + 600.0

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        # Simulate Vault returning a minted token whose publication was blocked by invalidation.
        payload = {"ok": True, "access_token": f"ephemeral-{calls}", "valid_until": valid_until}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/agent-vault" if name == "agent-vault" else None,
    )
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert auth_cache.get_or_mint_ado_aad_token(resource) == "ephemeral-1"
    assert list(local_cache_dir.glob("*")) == []
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "ephemeral-2"
    assert calls == 2
    assert auth_cache.VAULT_SUBPROCESS_TIMEOUT_S >= 30.0


def test_get_or_mint_ignores_stale_local_file_when_vault_is_reachable_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_cache_dir = tmp_path / "apr-cache-vault-err"
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.setenv(auth_cache.AAD_CACHE_DIR_ENV, str(local_cache_dir))
    monkeypatch.delenv(auth_cache.AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.delenv(auth_cache.AAD_VAULT_CACHE_DISABLE_ENV, raising=False)

    resource = "499b84ac-1321-427f-aa17-267ca6975798"
    auth_cache.write_cached_ado_aad_token(resource, "stale-local-token", time.time() + 600.0)

    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/agent-vault" if name == "agent-vault" else None,
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **_kw: subprocess.CompletedProcess(
            argv, 1, stdout=json.dumps({"ok": False, "error": "az failed"}), stderr="",
        ),
    )

    assert auth_cache.get_or_mint_ado_aad_token(resource) is None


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

    az_calls = 0
    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/az" if name == "az" else None,
    )

    def fake_az_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal az_calls
        az_calls += 1
        payload = {"accessToken": "direct-az-tok", "expires_on": int(time.time() + 1800)}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_az_run)

    tok1 = auth_cache.get_or_mint_ado_aad_token("499b84ac-1321-427f-aa17-267ca6975798")
    tok2 = auth_cache.get_or_mint_ado_aad_token("499b84ac-1321-427f-aa17-267ca6975798")
    assert tok1 == "direct-az-tok"
    assert tok2 == "direct-az-tok"
    assert az_calls == 1
