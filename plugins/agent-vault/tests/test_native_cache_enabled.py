"""Tests for native global config.json cache_enabled opt-in."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_vault import cache as cache_mod
from agent_vault import config as config_mod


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
    monkeypatch.setattr(config_mod.time, "monotonic", lambda: clock)

    attempts = 0
    real_load = config_mod.load_global_config

    def flaky_load(*, strict: bool = False) -> dict[str, object]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient read failure")
        return real_load(strict=strict)

    monkeypatch.setattr(config_mod, "load_global_config", flaky_load)

    # Initial transient failure returns False and does not hammer within backoff.
    assert cache_mod.cache_enabled() is False
    assert attempts == 1
    clock += config_mod._NATIVE_CACHE_ENABLED_ERROR_BACKOFF_SECONDS / 2
    assert cache_mod.cache_enabled() is False
    assert attempts == 1

    # Once backoff expires, unchanged file metadata is retried and recovers.
    clock += config_mod._NATIVE_CACHE_ENABLED_ERROR_BACKOFF_SECONDS
    assert cache_mod.cache_enabled() is True
    assert attempts == 2

    # Valid snapshot is reused afterward.
    clock += config_mod._NATIVE_CACHE_ENABLED_ERROR_BACKOFF_SECONDS * 10
    assert cache_mod.cache_enabled() is True
    assert attempts == 2
