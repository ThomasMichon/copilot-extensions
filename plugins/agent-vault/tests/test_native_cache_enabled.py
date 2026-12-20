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

    with pytest.raises(RuntimeError, match="only allowed in native global"):
        config_mod._validate_config_data({"cache_enabled": True}, "repo", allow_native_only=False)
