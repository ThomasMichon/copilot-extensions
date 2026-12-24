"""Concurrency regression tests for ``agent_vault.token_cache``."""

from __future__ import annotations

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
