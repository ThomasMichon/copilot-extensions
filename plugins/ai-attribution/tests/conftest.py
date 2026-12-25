"""Shared pytest fixtures isolating ai-attribution tests from host COPILOT_HOME."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _clear_copilot_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_HOME", raising=False)
