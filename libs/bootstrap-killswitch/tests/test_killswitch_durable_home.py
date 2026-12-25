"""Tests for COPILOT_EXTENSIONS_DURABLE_HOME override in pretool_killswitch."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_MODULE_PATH = Path(__file__).resolve().parents[1] / "pretool_killswitch.py"


def _load_module() -> object:
    spec = importlib.util.spec_from_file_location("pretool_killswitch_test", _MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pretool_killswitch_honors_durable_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    durable = tmp_path / "durable"
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("PRETOOL_KILLSWITCH_STATE_FILE", raising=False)
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", str(durable))
    state_file = getattr(module, "state_file")
    assert state_file() == durable / "killSwitches" / "pretool-killswitch.json"


def test_pretool_killswitch_rejects_relative_durable_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_module()
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("PRETOOL_KILLSWITCH_STATE_FILE", raising=False)
    monkeypatch.setenv("COPILOT_EXTENSIONS_DURABLE_HOME", "relative/durable")
    state_file = getattr(module, "state_file")
    with pytest.raises(ValueError, match="COPILOT_EXTENSIONS_DURABLE_HOME must be an absolute path"):
        state_file()
