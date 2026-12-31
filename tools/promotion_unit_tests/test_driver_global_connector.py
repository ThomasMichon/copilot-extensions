"""Run original global connector assertions with the Core host and service replaced."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
APPLICATION = ROOT / "plugins/agent-remote-driver/src/agent_remote_driver_app"


def _load_source(name: str, path: Path, *, package: Path | None = None) -> ModuleType:
    specification = importlib.util.spec_from_file_location(
        name, path, submodule_search_locations=[str(package)] if package else None,
    )
    assert specification and specification.loader
    module = importlib.util.module_from_spec(specification)
    sys.modules[name] = module
    try:
        specification.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


_LIBRARIES = (
    ("dropin-registry", "dropin_registry"),
    ("plugin-resolve", "plugin_resolve"),
    ("single-instance-lease", "single_instance_lease"),
    ("plugin-activation", "plugin_activation"),
)
_OWNED = {package for _, package in _LIBRARIES} | {"agent_remote_driver_app"}


def _owned_names() -> list[str]:
    return [name for name in sys.modules if name.split(".", 1)[0] in _OWNED]


# This file's modules are loaded from the repository, then removed again so other
# tests see their own modules; the fixture below installs them only per test.
_previous = {name: sys.modules.pop(name) for name in _owned_names()}
for _library, _package in _LIBRARIES:
    _source = ROOT / "libs" / _library / "src" / _package
    _load_source(_package, _source / "__init__.py", package=_source)


@contextmanager
def _replaced_host() -> Iterator[None]:
    names = (
        "agent_remote_driver", "agent_remote_driver.session_host",
        "agent_remote_driver.session_host.launcher",
    )
    original = {name: sys.modules.get(name) for name in names}
    for name in names:
        sys.modules[name] = ModuleType(name)
    for name in names[:-1]:
        sys.modules[name].__path__ = []

    def host_main(_arguments: list[str]) -> int:
        raise AssertionError("The replaced Core host must be patched by the original test")

    sys.modules[names[-1]].main = host_main  # type: ignore[attr-defined]
    try:
        yield
    finally:
        for name, module in original.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


def _unpatched_service_runtime() -> None:
    raise AssertionError("The replaced service runtime must be patched by the original test")


_service = ModuleType("agent_remote_driver_app.service_lifecycle")
_service.retain_host_runtime = _unpatched_service_runtime  # type: ignore[attr-defined]
for _name in ("agent_remote_driver_app", "agent_remote_driver_app.global_connector"):
    sys.modules.pop(_name, None)
sys.modules["agent_remote_driver_app.service_lifecycle"] = _service
with _replaced_host():
    _application = _load_source(
        "agent_remote_driver_app", APPLICATION / "__init__.py", package=APPLICATION,
    )
_application.service_lifecycle = _service  # type: ignore[attr-defined]
_application.global_connector = _load_source(  # type: ignore[attr-defined]
    "agent_remote_driver_app.global_connector", APPLICATION / "global_connector.py",
)
_original = _load_source(
    "promotion_original_driver_global_connector",
    ROOT / "tools/promotion_unit_originals/agent_remote_driver_global_connector.py",
)
_OWN_MODULES = {name: sys.modules.pop(name) for name in _owned_names()}
sys.modules.update(_previous)


@pytest.fixture(autouse=True)
def _own_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _owned_names():
        monkeypatch.delitem(sys.modules, name)
    for name, module in _OWN_MODULES.items():
        monkeypatch.setitem(sys.modules, name, module)


@pytest.fixture(autouse=True)
def _synthetic_file_operations(monkeypatch: pytest.MonkeyPatch, _own_modules: None) -> None:
    state = sys.modules["plugin_activation"].state
    monkeypatch.setattr(state, "open_binary_shared", lambda path: path.open("rb"))
    monkeypatch.setattr(state, "_replace_state", os.replace)


# Real directory symlinks need a privilege Windows packets may lack, and a skipped
# unit is refused; the plugin suite keeps the real-symlink check.
_SYNTHETIC = {"test_symlinked_launch_subdirectory_applies_checkout_override"}

for _name, _function in vars(_original).items():
    if _name.startswith("test_") and _name not in _SYNTHETIC:
        assert _name not in globals(), f"duplicate original global connector test: {_name}"
        globals()[_name] = _function


def test_symlinked_launch_subdirectory_applies_checkout_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "cli-state"
    root = _original._global(home)
    target = _original._launch(home) / "src"
    alias = tmp_path / "alias"
    alias.mkdir()
    original_resolve = Path.resolve

    def resolve(path: Path, *args: Any, **kwargs: Any) -> Path:
        return target if path == alias else original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    environment = _original._environment(home, root)
    selection = json.loads(environment["COPILOT_DRIVER_NATIVE_CONNECTOR"])
    selection["cwd"] = str(alias)
    environment["COPILOT_DRIVER_NATIVE_CONNECTOR"] = json.dumps(selection)
    connector = _original.global_connector
    connector.require_selected_global(environment)
    _original._write(target.parent / ".github" / "copilot" / "settings.local.json", {
        "enabledPlugins": {"agent-remote-driver@selected": False},
    })
    with pytest.raises(ValueError, match="Global Driver activation"):
        connector.require_selected_global(environment)
