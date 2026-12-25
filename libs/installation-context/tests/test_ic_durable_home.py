"""Tests for COPILOT_EXTENSIONS_DURABLE_HOME override in installation-context."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SDK_PATH = Path(__file__).resolve().parents[1] / "installation_context.py"


def _load_sdk() -> object:
    spec = importlib.util.spec_from_file_location("installation_context_override_test", _SDK_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_default_durable_home_honors_env_override(tmp_path: Path) -> None:
    sdk = _load_sdk()
    helper = getattr(sdk, "_default_durable_home")
    custom = tmp_path / "durable-q"
    home = tmp_path / "home"
    assert helper(None, home, {"COPILOT_EXTENSIONS_DURABLE_HOME": str(custom)}) == custom
    assert helper(str(tmp_path / "explicit"), home, {"COPILOT_EXTENSIONS_DURABLE_HOME": str(custom)}) == tmp_path / "explicit"
    assert helper(None, home, {}) == home / ".copilot-extensions"


def test_default_durable_home_rejects_relative_env_override(tmp_path: Path) -> None:
    sdk = _load_sdk()
    helper = getattr(sdk, "_default_durable_home")
    error_cls = getattr(sdk, "InstallationContextError")
    with pytest.raises(error_cls, match="COPILOT_EXTENSIONS_DURABLE_HOME must be absolute"):
        helper(None, tmp_path / "home", {"COPILOT_EXTENSIONS_DURABLE_HOME": "relative/durable"})
