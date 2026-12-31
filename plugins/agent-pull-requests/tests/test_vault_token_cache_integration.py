"""Tests for ``agent-pull-requests`` integration with ``agent-vault token-cache``."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests import protocol_ado_auth_cache as auth_cache
from agent_pull_requests.protocol_base import ResolvedToken


def _write_rev_fixture(path: Path, rev: int) -> None:
    path.write_text(f"{rev}\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(path, 0o600)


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
            _write_rev_fixture(rev_file, 2)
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

    # On Windows, Vault-returned tokens must NEVER be persisted as plaintext JSON on disk.
    if sys.platform == "win32":
        assert list(local_cache_dir.glob("ado-aad-vault-*.json")) == []
        for p in local_cache_dir.glob("*"):
            assert "vault-tok-1" not in p.read_text(encoding="utf-8")

    # Second warm lookup (same process) validates .rev directly with ZERO subprocess spawns.
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "vault-tok-1"
    assert len(invocations) == 1

    # On POSIX, a fresh process (cleared memory cache) also hits the 0600 revision-tagged file.
    if sys.platform != "win32":
        auth_cache._VAULT_MEM_CACHE.clear()
        assert auth_cache.get_or_mint_ado_aad_token(resource) == "vault-tok-1"
        assert len(invocations) == 1

    # Another process invalidates via Vault (bumping .rev to 1) -> immediate miss & re-query!
    _write_rev_fixture(rev_file, 1)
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


def test_vault_fast_path_isolates_vault_token_cache_dir_and_timeout_headroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_cache_dir = tmp_path / "apr-cache-dirs"
    vault_dir_a = tmp_path / "vault-a"
    vault_dir_b = tmp_path / "vault-b"
    vault_dir_a.mkdir()
    vault_dir_b.mkdir()
    rev_a = vault_dir_a / "tok-a.rev"
    rev_b = vault_dir_b / "tok-b.rev"
    az_dir = tmp_path / "az"
    az_dir.mkdir()
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.setenv(auth_cache.AAD_CACHE_DIR_ENV, str(local_cache_dir))
    monkeypatch.delenv(auth_cache.AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.delenv(auth_cache.AAD_VAULT_CACHE_DISABLE_ENV, raising=False)

    resource = "499b84ac-1321-427f-aa17-267ca6975798"
    valid_until = time.time() + 600.0
    calls = 0

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        cur_dir = auth_cache._vault_token_cache_dir_key()
        if cur_dir.endswith("vault-a"):
            payload = {
                "ok": True,
                "access_token": "tok-dir-a",
                "valid_until": valid_until,
                "rev": 0,
                "rev_path": str(rev_a),
            }
        else:
            payload = {
                "ok": True,
                "access_token": "tok-dir-b",
                "valid_until": valid_until,
                "rev": 0,
                "rev_path": str(rev_b),
            }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(
        shutil, "which", lambda name: "/usr/bin/agent-vault" if name == "agent-vault" else None,
    )
    monkeypatch.setattr(subprocess, "run", fake_run)

    monkeypatch.setenv(auth_cache.VAULT_TOKEN_CACHE_DIR_ENV, str(vault_dir_a))
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "tok-dir-a"
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "tok-dir-a"
    assert calls == 1

    # Switching AGENT_VAULT_TOKEN_CACHE_DIR to dir B must NOT return dir A's token.
    key_a = auth_cache._vault_token_cache_dir_key()
    monkeypatch.setenv(auth_cache.VAULT_TOKEN_CACHE_DIR_ENV, str(vault_dir_b))
    key_b = auth_cache._vault_token_cache_dir_key()
    assert auth_cache._vault_fast_path_file(
        resource, profile_fp="fp", vault_dir_key=key_a,
    ) != auth_cache._vault_fast_path_file(
        resource, profile_fp="fp", vault_dir_key=key_b,
    )
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "tok-dir-b"
    assert calls == 2

    # With AGENT_VAULT_TOKEN_CACHE_DIR unset, switching AGENT_VAULT_HOME must also isolate keys.
    monkeypatch.delenv(auth_cache.VAULT_TOKEN_CACHE_DIR_ENV, raising=False)
    home_a = tmp_path / "vault-home-a"
    home_b = tmp_path / "vault-home-b"
    (home_a / "token-cache").mkdir(parents=True)
    (home_b / "token-cache").mkdir(parents=True)
    rev_ha = home_a / "token-cache" / "tok-ha.rev"
    rev_hb = home_b / "token-cache" / "tok-hb.rev"

    def fake_home_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        cur_root = auth_cache._vault_token_cache_dir_key()
        if "vault-home-a" in cur_root:
            payload = {
                "ok": True,
                "access_token": "tok-home-a",
                "valid_until": valid_until,
                "rev": 1,
                "rev_path": str(rev_ha),
            }
            _write_rev_fixture(rev_ha, 1)
        else:
            payload = {
                "ok": True,
                "access_token": "tok-home-b",
                "valid_until": valid_until,
                "rev": 1,
                "rev_path": str(rev_hb),
            }
            _write_rev_fixture(rev_hb, 1)
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_home_run)
    monkeypatch.setenv(auth_cache.VAULT_HOME_ENV, str(home_a))
    hk_a = auth_cache._vault_token_cache_dir_key()
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "tok-home-a"
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "tok-home-a"
    assert calls == 3

    monkeypatch.setenv(auth_cache.VAULT_HOME_ENV, str(home_b))
    hk_b = auth_cache._vault_token_cache_dir_key()
    assert hk_a != hk_b
    assert auth_cache._vault_fast_path_file(
        resource, profile_fp="fp", vault_dir_key=hk_a,
    ) != auth_cache._vault_fast_path_file(
        resource, profile_fp="fp", vault_dir_key=hk_b,
    )
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "tok-home-b"
    assert calls == 4

    # Vault put() replacement bumps .rev (1 -> 2), so fast path holding A misses and fetches B.
    _write_rev_fixture(rev_hb, 2)

    def fake_replaced_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        payload = {
            "ok": True,
            "access_token": "tok-home-b-replaced",
            "valid_until": valid_until,
            "rev": 2,
            "rev_path": str(rev_hb),
        }
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_replaced_run)
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "tok-home-b-replaced"
    assert calls == 5
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "tok-home-b-replaced"
    assert calls == 5
    assert auth_cache.VAULT_SUBPROCESS_TIMEOUT_S > 30.0 + 25.0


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
    assert auth_cache.VAULT_SUBPROCESS_TIMEOUT_S >= 65.0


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


def test_vault_lookup_retires_legacy_entry_before_invalidation_and_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Successful Vault adoption must unlink pre-existing untagged legacy ado-aad-*.json."""
    local_cache_dir = tmp_path / "apr-retire"
    az_dir = tmp_path / "az-retire"
    az_dir.mkdir()
    rev_file = tmp_path / "vault-retire.rev"
    _write_rev_fixture(rev_file, 1)
    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.setenv(auth_cache.AAD_CACHE_DIR_ENV, str(local_cache_dir))
    monkeypatch.delenv(auth_cache.AAD_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.delenv(auth_cache.AAD_VAULT_CACHE_DISABLE_ENV, raising=False)

    resource = "499b84ac-1321-427f-aa17-267ca6975798"
    # Seed a pre-existing untagged legacy entry holding a soon-to-be-invalidated token.
    auth_cache.write_cached_ado_aad_token(resource, "stale-legacy-tok", time.time() + 1800.0)
    assert auth_cache.read_cached_ado_aad_token(resource) == "stale-legacy-tok"

    vault_available = {"on": True}
    az_calls = {"n": 0}
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: (
            "/usr/bin/agent-vault"
            if name == "agent-vault" and vault_available["on"]
            else ("/usr/bin/az" if name == "az" else None)
        ),
    )

    def fake_run(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "agent-vault" in argv[0]:
            payload = {
                "ok": True,
                "access_token": "vault-adopted-tok",
                "valid_until": time.time() + 1800.0,
                "rev": 1,
                "rev_path": str(rev_file),
            }
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        az_calls["n"] += 1
        payload = {"accessToken": "fresh-post-outage-tok", "expires_on": int(time.time() + 1800)}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # 1) Vault lookup succeeds and retires the legacy untagged file.
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "vault-adopted-tok"
    assert auth_cache.read_cached_ado_aad_token(resource) is None

    # 2) Another process invalidates Vault's token (bumps .rev) and agent-vault goes offline.
    _write_rev_fixture(rev_file, 2)
    vault_available["on"] = False

    # 3) Fallback must NOT return stale-legacy-tok; it mints a fresh token via az.
    assert auth_cache.get_or_mint_ado_aad_token(resource) == "fresh-post-outage-tok"
    assert az_calls["n"] == 1

