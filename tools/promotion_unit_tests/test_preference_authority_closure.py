"""Pure-unit parity guard between bundled Host Python modules and authority digests."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
for _src in (
    ROOT / "libs" / "copilot-driver-core" / "src",
    ROOT / "libs" / "agent-procutil" / "src",
):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from agent_remote_driver import preference_attestation as a  # noqa: E402
from agent_remote_driver.session_host import bundle  # noqa: E402


def test_authority_modules_match_staged_python_driver_closure() -> None:
    names: set[str] = set()
    non_python: list[str] = []
    pkg_root = bundle._pkg_root()
    for relative in bundle._DRIVER_MODULES:
        assert (pkg_root / relative).is_file(), relative
        if not relative.endswith(".py"):
            non_python.append(relative)
            continue
        module = "agent_remote_driver." + relative.removesuffix(".py").replace("/", ".")
        names.add(module.removesuffix(".__init__"))
    assert all(path.endswith(".mjs") for path in non_python), non_python
    assert len(a.AUTHORITY_MODULES) == len(set(a.AUTHORITY_MODULES))
    assert set(a.AUTHORITY_MODULES) == names | {"agent_procutil"}


def test_component_digest_binds_every_authority_module_and_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = a.component_digest()
    assert len(before) == 64
    consent = json.loads(
        (
            ROOT
            / "plugins"
            / "agent-bridge"
            / "contract"
            / "fixtures"
            / "session-host"
            / "current"
            / "wrapper-consent.json"
        ).read_text(encoding="utf-8"),
    )
    assert consent["authority_modules"] == list(a.AUTHORITY_MODULES)
    assert consent["component_digest"] == before

    original = importlib.util.find_spec
    for component in a.AUTHORITY_MODULES:
        def changed(name: str, target: str = component) -> Any:
            spec = original(name)
            if name == target:
                assert spec is not None and spec.loader is not None
                get_source = getattr(spec.loader, "get_source")
                source = get_source(name)
                return SimpleNamespace(
                    loader=SimpleNamespace(get_source=lambda _ignored: source + "\n# changed\n"),
                )
            return spec

        monkeypatch.setattr(importlib.util, "find_spec", changed)
        assert a.component_digest() != before, component
