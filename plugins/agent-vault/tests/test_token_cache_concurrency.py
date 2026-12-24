"""Concurrency regression tests for ``agent_vault.token_cache``."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_vault import token_cache
from agent_vault.token_cache import TOKEN_CACHE_DISABLE_ENV, TokenCacheStore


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
