"""Concurrency regression tests for ``agent_vault.token_cache``."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import pytest

from agent_vault import cli, config, token_cache, token_cache_cli
from agent_vault.token_cache import (
    TOKEN_CACHE_DIR_ENV,
    TOKEN_CACHE_DISABLE_ENV,
    TokenCacheStore,
)


def test_concurrent_get_reading_committed_rev_does_not_fail_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent ``get()`` observing the new ``.rev`` must not cause ``put()`` to fail."""
    cache_dir = tmp_path / "conc-get-put"
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    now = 1_800_000_000.0
    store = TokenCacheStore(cache_dir=cache_dir)

    orig_write = token_cache._atomic_write_private
    concurrent_get_seen: list[tuple[str, float] | None] = []

    def write_and_trigger_concurrent_get(path: Path, blob: bytes) -> bool:
        ok = orig_write(path, blob)
        if ok and path.suffix == ".rev":
            # Immediately after .rev commits on disk, before put() acquires self._guard,
            # simulate a concurrent get() on the SAME store reading the new .rev from disk.
            concurrent_get_seen.append(
                store.get("custom", "res-conc", profile_fp="", now=now + 1.0),
            )
        return ok

    monkeypatch.setattr(token_cache, "_atomic_write_private", write_and_trigger_concurrent_get)

    stored = store.put("custom", "res-conc", "tok-fresh", now + 600.0, profile_fp="", now=now)
    assert stored is not None
    assert len(concurrent_get_seen) == 1
    assert concurrent_get_seen[0] is not None
    assert concurrent_get_seen[0][0] == "tok-fresh"

    hit = store.get("custom", "res-conc", profile_fp="", now=now + 2.0)
    assert hit is not None and hit[0] == "tok-fresh"


def test_acquire_token_recovers_when_az_profile_changes_during_ipc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Disk fallback recomputes Azure profile fingerprint after IPC instead of reusing stale fp."""
    home = tmp_path / "vault-home-switch"
    az_dir = tmp_path / "az-switch"
    az_dir.mkdir()
    profile = az_dir / "azureProfile.json"
    profile.write_text('{"subscriptions":[{"id":"acct-1"}]}', encoding="utf-8")

    monkeypatch.setenv("AZURE_CONFIG_DIR", str(az_dir))
    monkeypatch.delenv(TOKEN_CACHE_DIR_ENV, raising=False)
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(config, "home_dir", lambda: home)
    monkeypatch.setattr(token_cache_cli, "_service_ipc_supported", lambda: True)

    def ipc_with_profile_change(
        _req: dict[str, Any], *, timeout: float = 0.0, **_kw: Any,
    ) -> dict[str, Any]:
        _ = timeout
        # Simulate `az account set` mutating the Azure profile while service IPC is in flight.
        profile.write_text('{"subscriptions":[{"id":"acct-2-switched"}]}', encoding="utf-8")
        return {
            "ok": False,
            "code": "az_profile_mismatch",
            "error": "caller Azure profile differs from service environment",
        }

    monkeypatch.setattr(cli, "send_command", ipc_with_profile_change)
    monkeypatch.setattr(
        token_cache,
        "_mint_az_access_token",
        lambda _res, *, now, **_kw: ("fresh-acct2-tok", now + 600.0, ""),
    )

    res = token_cache_cli.acquire_token("az", "res-switch")
    assert res["ok"] is True
    assert res["transport"] == "disk"
    assert res["access_token"] == "fresh-acct2-tok"
    assert res["cached"] is False

    # Verify token was published under the updated acct-2 profile fingerprint.
    store = TokenCacheStore(cache_dir=home / "token-cache")
    hit = store.get("az", "res-switch", az_dir=az_dir)
    assert hit is not None and hit[0] == "fresh-acct2-tok"


def test_windows_token_cache_cli_skips_service_ipc_for_all_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows, token_cache_cli must never dial the default-DACL named pipe."""
    home = tmp_path / "vault-home-win"
    monkeypatch.delenv(TOKEN_CACHE_DIR_ENV, raising=False)
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setattr(config, "home_dir", lambda: home)

    # Confirm the platform predicate disables service IPC on win32 and enables it on linux.
    with monkeypatch.context() as mp:
        mp.setattr(sys, "platform", "win32")
        assert token_cache_cli._service_ipc_supported() is False
    with monkeypatch.context() as mp:
        mp.setattr(sys, "platform", "linux")
        assert token_cache_cli._service_ipc_supported() is True

    monkeypatch.setattr(token_cache_cli, "_service_ipc_supported", lambda: False)

    def forbid_ipc(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("token_cache_cli must skip service IPC on Windows")

    monkeypatch.setattr(cli, "send_command", forbid_ipc)

    put_res = token_cache_cli.store_token("custom", "res-win", "win-secret-tok", ttl_seconds=300.0)
    assert put_res["ok"] is True and put_res["transport"] == "disk"

    get_res = token_cache_cli.acquire_token("custom", "res-win")
    assert get_res["ok"] is True and get_res["transport"] == "disk"
    assert get_res["access_token"] == "win-secret-tok"

    inv_res = token_cache_cli.invalidate_token("custom", "res-win")
    assert inv_res["ok"] is True and inv_res["removed"] is True


def test_get_or_mint_rejects_warm_cache_hit_when_az_profile_mismatches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit Azure profile_fp must match live az_dir even when a warm entry is cached."""
    cache_dir = tmp_path / "warm-fp"
    az_dir = tmp_path / "az-warm"
    az_dir.mkdir()
    profile = az_dir / "azureProfile.json"
    profile.write_text('{"subscriptions":[{"id":"acct-1"}]}', encoding="utf-8")
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)

    now = time.time()
    fp_acct1 = token_cache.azure_profile_fingerprint(az_dir)
    store = TokenCacheStore(cache_dir=cache_dir)
    assert store.put("az", "res-warm", "acct1-token", now + 600.0, profile_fp=fp_acct1, now=now)

    # While az_dir matches fp_acct1, warm cache hit succeeds.
    hit = store.get_or_mint("az", "res-warm", profile_fp=fp_acct1, az_dir=az_dir, now=now + 1.0)
    assert hit["ok"] is True and hit["cached"] is True and hit["access_token"] == "acct1-token"

    # After `az account set` mutates azureProfile.json, stale fp_acct1 must NOT return warm hit!
    profile.write_text('{"subscriptions":[{"id":"acct-2-changed"}]}', encoding="utf-8")
    mismatch = store.get_or_mint(
        "az", "res-warm", profile_fp=fp_acct1, az_dir=az_dir, now=now + 2.0,
    )
    assert mismatch["ok"] is False
    assert mismatch["code"] == "az_profile_mismatch"


def test_atomic_write_private_handles_short_writes_and_rejects_zero_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    real_write = os.write
    chunks: list[int] = []

    def short_write(fd: int, data: Any) -> int:
        raw = bytes(data)
        step = min(3, len(raw))
        chunks.append(step)
        return real_write(fd, raw[:step])

    monkeypatch.setattr(os, "write", short_write)
    target = tmp_path / "private-short.bin"
    payload = b"0123456789abcdef"
    assert token_cache._atomic_write_private(target, payload) is True
    assert target.read_bytes() == payload
    assert len(chunks) > 1

    monkeypatch.setattr(os, "write", lambda _fd, _data: 0)
    target2 = tmp_path / "private-zero.bin"
    assert token_cache._atomic_write_private(target2, payload) is False
    assert not target2.exists()


def test_store_binds_cache_dir_at_construction_across_env_switches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    dir_a = tmp_path / "dir-a"
    dir_b = tmp_path / "dir-b"
    abs_a = Path(os.path.abspath(os.fspath(dir_a)))
    abs_b = Path(os.path.abspath(os.fspath(dir_b)))
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    monkeypatch.setenv(TOKEN_CACHE_DIR_ENV, str(dir_a))

    now = time.time()
    store_a = TokenCacheStore()
    assert store_a.cache_dir == abs_a
    assert store_a.put("custom", "res-bind", "tok-a", now + 600.0, profile_fp="", now=now)

    # Switching AGENT_VAULT_TOKEN_CACHE_DIR must not redirect an existing store instance.
    monkeypatch.setenv(TOKEN_CACHE_DIR_ENV, str(dir_b))
    assert store_a.cache_dir == abs_a
    assert store_a.get("custom", "res-bind", profile_fp="", now=now + 1.0) is not None

    # A new store bound to dir_b sees an empty directory, not dir_a's token.
    store_b = TokenCacheStore()
    assert store_b.cache_dir == abs_b
    assert store_b.get("custom", "res-bind", profile_fp="", now=now + 1.0) is None


def test_symlinked_cache_root_is_rejected_without_writing_to_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    real_target = tmp_path / "real-target"
    real_target.mkdir()
    link_dir = tmp_path / "link-cache"
    try:
        os.symlink(real_target, link_dir, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    store = TokenCacheStore(cache_dir=link_dir)
    assert store.cache_dir == Path(os.path.abspath(os.fspath(link_dir)))
    assert store.put("custom", "res-sym", "secret", time.time() + 600.0, profile_fp="") is None
    assert list(real_target.iterdir()) == []


def test_implicit_az_profile_switch_while_waiting_on_lock_returns_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_dir = tmp_path / "implicit-switch"
    az_dir = tmp_path / "az-implicit"
    az_dir.mkdir()
    profile = az_dir / "azureProfile.json"
    profile.write_text('{"subscriptions":[{"id":"acct-old"}]}', encoding="utf-8")
    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)

    now = time.time()
    fp_old = token_cache.azure_profile_fingerprint(az_dir)
    store = TokenCacheStore(cache_dir=cache_dir)
    assert store.put("az", "res-imp", "old-acct-tok", now + 600.0, profile_fp=fp_old, now=now)

    # Simulate profile changing between pre-lock fingerprint capture and post-lock validation.
    real_fp = token_cache.azure_profile_fingerprint
    calls = {"n": 0}

    def flipping_fp(d: Path | None = None) -> str:
        calls["n"] += 1
        if calls["n"] == 2:
            profile.write_text('{"subscriptions":[{"id":"acct-new"}]}', encoding="utf-8")
        return real_fp(d)

    monkeypatch.setattr(token_cache, "azure_profile_fingerprint", flipping_fp)
    res = store.get_or_mint("az", "res-imp", profile_fp=None, az_dir=az_dir, now=now + 1.0)
    assert res["ok"] is False
    assert res["code"] == "az_profile_mismatch"


def test_zero_and_negative_jwt_exp_are_rejected_as_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import base64
    import json

    monkeypatch.delenv(TOKEN_CACHE_DISABLE_ENV, raising=False)
    store = TokenCacheStore(cache_dir=tmp_path / "zero-exp")
    now = time.time()
    for exp_val in (0, -1):
        hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
        pay = base64.urlsafe_b64encode(
            json.dumps({"exp": exp_val}).encode("utf-8"),
        ).decode("ascii").rstrip("=")
        jwt = f"{hdr}.{pay}.sig"
        assert token_cache._jwt_expiry_epoch(jwt) == float(exp_val)
        parsed_tok, _ = token_cache.parse_az_token_json(
            json.dumps({"accessToken": jwt, "expires_on": int(now + 3600)}),
            now=now,
        )
        assert parsed_tok is None
        assert store.put("custom", f"res-{exp_val}", jwt, now + 3600.0, profile_fp="", now=now) is None



