"""Tests for COPILOT_EXTENSIONS_CACHE_HOME override in python_cache_store."""
from __future__ import annotations

from pathlib import Path

import pytest

from agent_procutil import python_cache_store as store


def test_user_cache_honors_absolute_copilot_extensions_cache_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom = tmp_path / "custom-cache"
    monkeypatch.setenv("COPILOT_EXTENSIONS_CACHE_HOME", str(custom))
    assert store.normalized(store.user_cache()) == store.normalized(custom)


def test_user_cache_rejects_relative_copilot_extensions_cache_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_CACHE_HOME", "relative/cache")
    with pytest.raises(ValueError, match="COPILOT_EXTENSIONS_CACHE_HOME must be absolute"):
        store.user_cache()
