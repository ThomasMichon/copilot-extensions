"""Tests for native global config.json cache_enabled opt-in."""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_vault import cache as cache_mod
from agent_vault import config as config_mod
from agent_vault import service_cache as service_cache_mod
from agent_vault import service_cache_store as service_cache_store_mod


def test_native_global_config_cache_enabled_and_env_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv(cache_mod.CACHE_ENABLE_ENV, raising=False)
    monkeypatch.delenv(cache_mod.CACHE_DIR_ENV, raising=False)

    absent = tmp_path / "absent.json"
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(absent))
    assert cache_mod.cache_enabled() is False

    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"cache_enabled": True}), encoding="utf-8")
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(cfg))
    assert cache_mod.cache_enabled() is True

    # Explicit AGENT_VAULT_CACHE=0 overrides native global config opt-in.
    monkeypatch.setenv(cache_mod.CACHE_ENABLE_ENV, "0")
    assert cache_mod.cache_enabled() is False

    # Explicit AGENT_VAULT_CACHE=1 re-enables even if native config is false.
    cfg.write_text(json.dumps({"cache_enabled": False}), encoding="utf-8")
    monkeypatch.setenv(cache_mod.CACHE_ENABLE_ENV, "1")
    assert cache_mod.cache_enabled() is True


def test_cache_enabled_validation_is_native_only_strict_bool() -> None:
    config_mod._validate_config_data({"cache_enabled": True}, "global", allow_native_only=True)
    config_mod._validate_config_data({"cache_enabled": False}, "global", allow_native_only=True)

    with pytest.raises(RuntimeError, match="cache_enabled must be a boolean"):
        config_mod._validate_config_data({"cache_enabled": "yes"}, "global", allow_native_only=True)

    with pytest.raises(RuntimeError, match="cache_enabled must be a boolean"):
        config_mod._validate_config_data({"cache_enabled": None}, "global", allow_native_only=True)

    with pytest.raises(RuntimeError, match="only allowed in native global"):
        config_mod._validate_config_data({"cache_enabled": True}, "repo", allow_native_only=False)

    with pytest.raises(RuntimeError, match="only allowed in native global"):
        config_mod._validate_config_data({"cache_enabled": None}, "repo", allow_native_only=False)


def test_native_cache_enabled_reuses_stat_snapshot_and_observes_updates(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv(cache_mod.CACHE_ENABLE_ENV, raising=False)
    monkeypatch.delenv(cache_mod.CACHE_DIR_ENV, raising=False)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"cache_enabled": True}), encoding="utf-8")
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(cfg))
    monkeypatch.setattr(config_mod, "_NATIVE_CACHE_ENABLED_SNAPSHOT", None)

    reads = 0
    real_load = config_mod.load_global_config

    def counted_load(*, strict: bool = False) -> dict[str, object]:
        nonlocal reads
        reads += 1
        return real_load(strict=strict)

    monkeypatch.setattr(config_mod, "load_global_config", counted_load)

    for _ in range(5):
        assert cache_mod.cache_enabled() is True
    assert reads == 1

    # Updating the file invalidates the stat snapshot and is observed immediately.
    cfg.write_text(json.dumps({"cache_enabled": False, "note": "updated"}), encoding="utf-8")
    assert cache_mod.cache_enabled() is False
    assert reads == 2

    # Removing the file resets to disabled without rereading.
    cfg.unlink()
    assert cache_mod.cache_enabled() is False
    assert reads == 2


def test_native_cache_enabled_retries_transient_read_error_after_backoff(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv(cache_mod.CACHE_ENABLE_ENV, raising=False)
    monkeypatch.delenv(cache_mod.CACHE_DIR_ENV, raising=False)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"cache_enabled": True}), encoding="utf-8")
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(cfg))
    monkeypatch.setattr(config_mod, "_NATIVE_CACHE_ENABLED_SNAPSHOT", None)

    clock = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: clock)

    attempts = 0
    real_load = config_mod.load_global_config

    def flaky_load(*, strict: bool = False) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient read failure")
        return real_load(strict=strict)

    monkeypatch.setattr(config_mod, "load_global_config", flaky_load)

    # Initial transient failure reports unavailable (None), not disabled, and backs off.
    assert cache_mod.cache_enabled_state() is None
    assert cache_mod.cache_enabled() is False
    assert attempts == 1
    clock += config_mod._NATIVE_CACHE_ENABLED_ERROR_BACKOFF_SECONDS / 2
    assert cache_mod.cache_enabled_state() is None
    assert cache_mod.cache_enabled() is False
    assert attempts == 1

    # Credential mutations during transient-failure backoff must fail closed rather than
    # silently skipping revocation/updates and later exposing stale cached secrets.
    store_calls: list[str] = []

    class FakeStore:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def invalidate(self, *_args: Any, **_kwargs: Any) -> bool:
            store_calls.append("invalidate")
            return True

        def put(self, *_args: Any, **_kwargs: Any) -> int:
            store_calls.append("put")
            return 7

    monkeypatch.setattr(service_cache_mod, "ServiceCacheStore", FakeStore)
    dummy_persistent = cast(cache_mod.PersistentCache, object())
    dummy_service = cast(Any, SimpleNamespace(_request_ctx=SimpleNamespace(group=None)))
    assert service_cache_mod.invalidate_entry(dummy_persistent, "db.kdbx", "entry", None) is False
    assert service_cache_store_mod.revoke_records(dummy_persistent, service_cache_store_mod.PREFIX) is False
    assert (
        service_cache_mod.remember_password(
            dummy_service, dummy_persistent, "db.kdbx", "entry", "new-pw", 7, None,
        )
        is None
    )
    assert store_calls == []

    # Once backoff expires, unchanged file metadata is retried, recovers, and mutations proceed.
    clock += config_mod._NATIVE_CACHE_ENABLED_ERROR_BACKOFF_SECONDS
    assert cache_mod.cache_enabled_state() is True
    assert cache_mod.cache_enabled() is True
    assert attempts == 2
    assert service_cache_mod.invalidate_entry(dummy_persistent, "db.kdbx", "entry", None) is True
    assert (
        service_cache_mod.remember_password(
            dummy_service, dummy_persistent, "db.kdbx", "entry", "new-pw", 7, None,
        )
        == 7
    )
    assert store_calls == ["invalidate", "put"]

    # Valid snapshot is reused afterward.
    clock += config_mod._NATIVE_CACHE_ENABLED_ERROR_BACKOFF_SECONDS * 10
    assert cache_mod.cache_enabled() is True
    assert attempts == 2


def test_native_cache_enabled_fails_closed_on_malformed_value_and_stat_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.delenv(cache_mod.CACHE_ENABLE_ENV, raising=False)
    monkeypatch.delenv(cache_mod.CACHE_DIR_ENV, raising=False)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"cache_enabled": "yes"}), encoding="utf-8")
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(cfg))
    monkeypatch.setattr(config_mod, "_NATIVE_CACHE_ENABLED_SNAPSHOT", None)

    clock = 200.0
    monkeypatch.setattr(time, "monotonic", lambda: clock)
    dummy_persistent = cast(cache_mod.PersistentCache, object())

    # Malformed cache_enabled (non-bool) reports unavailable (None) and fails revocation closed.
    assert cache_mod.cache_enabled_state() is None
    assert service_cache_mod.invalidate_entry(dummy_persistent, "db.kdbx", "entry", None) is False
    assert service_cache_store_mod.revoke_records(dummy_persistent, service_cache_store_mod.PREFIX) is False

    # Fixing the config file recovers cleanly.
    cfg.write_text(json.dumps({"cache_enabled": True, "fixed": 1}), encoding="utf-8")
    assert cache_mod.cache_enabled_state() is True

    # Non-FileNotFoundError stat failure (e.g. PermissionError) also fails closed, not absent.
    real_stat = Path.stat

    def deny_cfg(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == cfg:
            raise PermissionError("access denied")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", deny_cfg)
    assert cache_mod.cache_enabled_state() is None
    assert service_cache_mod.invalidate_entry(dummy_persistent, "db.kdbx", "entry", None) is False
    assert service_cache_store_mod.revoke_records(dummy_persistent, service_cache_store_mod.PREFIX) is False


def test_unavailable_config_blocks_warmed_read_and_inner_invalidate_and_disabled_revokes_existing_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import threading

    monkeypatch.delenv(cache_mod.CACHE_ENABLE_ENV, raising=False)
    monkeypatch.delenv(cache_mod.CACHE_DIR_ENV, raising=False)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"cache_enabled": True}), encoding="utf-8")
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(cfg))
    monkeypatch.setattr(config_mod, "_NATIVE_CACHE_ENABLED_SNAPSHOT", None)

    kpdb = str(tmp_path / "vault.kdbx")
    persistent = cache_mod.PersistentCache(base_dir=tmp_path / "cache")
    store = service_cache_store_mod.ServiceCacheStore(persistent, kpdb, "Aperture")
    assert store.put("Aperture/Secret", "password", "v1", 1, canonical=True) == 1
    assert store.record("Aperture/Secret", "password", canonical=True) is not None

    # 1. Warmed memory read must raise ServiceCacheUnavailable (never return stale value)
    #    when native config is unavailable.
    cfg.write_text("{broken-json", encoding="utf-8")
    monkeypatch.setattr(config_mod, "_NATIVE_CACHE_ENABLED_SNAPSHOT", None)
    fake_service = cast(
        Any,
        SimpleNamespace(
            _credential_lock=threading.Lock(),
            _request_ctx=SimpleNamespace(cache_warning=None, group="Aperture"),
            cache={(kpdb, "Aperture/Secret", "password"): "stale-warm"},
            _credential_generations={},
        ),
    )
    with pytest.raises(service_cache_mod.ServiceCacheUnavailable):
        service_cache_mod.read(fake_service, persistent, kpdb, "Aperture/Secret", "password", "Aperture", False)

    # 2. Inner ServiceCacheStore.invalidate() also fails closed if config becomes unavailable
    #    after an earlier check.
    assert store.invalidate("Aperture/Secret", "password", canonical=True) is False

    # 3. Explicitly disabling cache_enabled still revokes existing persisted records so
    #    re-enabling later cannot resurrect removed/locked credentials.
    cfg.write_text(json.dumps({"cache_enabled": False, "step": 1}), encoding="utf-8")
    assert cache_mod.cache_enabled_state() is False
    assert service_cache_mod.invalidate_entry(persistent, kpdb, "Aperture/Secret", "Aperture", "password") is True
    cfg.write_text(json.dumps({"cache_enabled": True, "step": 2}), encoding="utf-8")
    assert store.record("Aperture/Secret", "password", canonical=True) is None

    # Same for bulk lock revocation across disable -> lock -> re-enable.
    assert store.put("Aperture/Secret2", "password", "v2", 2, canonical=True) == 2
    cfg.write_text(json.dumps({"cache_enabled": False, "step": 3}), encoding="utf-8")
    assert service_cache_store_mod.revoke_records(persistent, service_cache_store_mod.PREFIX) is True
    cfg.write_text(json.dumps({"cache_enabled": True, "step": 4}), encoding="utf-8")
    assert store.record("Aperture/Secret2", "password", canonical=True) is None

    # 4. Disabled password change (legacy=False pre-mutation invalidation) also revokes
    #    legacy CLI password records so re-enabling cannot serve the old offline password.
    assert persistent.put("Aperture/LegacyPw", "password", "old-offline") is True
    cfg.write_text(json.dumps({"cache_enabled": False, "step": 5}), encoding="utf-8")
    assert (
        service_cache_mod.invalidate_entry(
            persistent, kpdb, "Aperture/LegacyPw", "Aperture", "password", legacy=False,
        )
        is True
    )
    cfg.write_text(json.dumps({"cache_enabled": True, "step": 6}), encoding="utf-8")
    assert persistent.get("Aperture/LegacyPw", "password") is None

    # 5. Fresh disabled PersistentCache resolves recovery compartment before checking
    #    whether persisted ciphertext exists (not the empty original root).
    from agent_vault import cache_recovery as cache_recovery_mod

    monkeypatch.setattr(cache_recovery_mod, "_require", lambda *_a, **_k: None)
    rec_root = tmp_path / "rec-cache"
    comp = rec_root / "preserved-cache" / "src1" / "current"
    comp.mkdir(parents=True)
    (rec_root / "cache-selection.json").write_text(
        json.dumps({"version": 1, "active": "preserved-cache/src1/current", "source": "src1"}),
        encoding="utf-8",
    )
    enabled_rec = cache_mod.PersistentCache(base_dir=rec_root)
    enabled_store = service_cache_store_mod.ServiceCacheStore(enabled_rec, kpdb, "Aperture")
    assert enabled_store.put("Aperture/Recovered", "password", "rec-v1", 1, canonical=True) == 1
    cfg.write_text(json.dumps({"cache_enabled": False, "step": 7}), encoding="utf-8")
    fresh_disabled = cache_mod.PersistentCache(base_dir=rec_root)
    assert service_cache_mod.invalidate_entry(fresh_disabled, kpdb, "Aperture/Recovered", "Aperture", "password") is True
    cfg.write_text(json.dumps({"cache_enabled": True, "step": 8}), encoding="utf-8")
    re_enabled = cache_mod.PersistentCache(base_dir=rec_root)
    assert service_cache_store_mod.ServiceCacheStore(re_enabled, kpdb, "Aperture").record(
        "Aperture/Recovered", "password", canonical=True,
    ) is None
