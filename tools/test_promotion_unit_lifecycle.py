"""Direct unittest adapters must restore registered resources on every exit."""
from __future__ import annotations

from collections.abc import Callable
import importlib.util
import os
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name: str, filename: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "tools/promotion_unit_tests" / filename,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


base = load("lifecycle_base_adapter", "test_trusted_harness_base.py")
host = load("lifecycle_host_adapter", "test_host_profile.py")


@pytest.mark.parametrize("family", ["base", "host"])
@pytest.mark.parametrize("failure", ["none", "setup", "teardown", "cleanup"])
def test_registered_cleanups_run_on_every_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: str, failure: str,
) -> None:
    key = "UNIT_LIFECYCLE_SENTINEL"
    before = os.environ.get(key)
    calls: list[str] = []

    class Case(unittest.TestCase):
        def setUp(self) -> None:
            calls.append("setup")
            patcher = mock.patch.dict(os.environ, {key: "active"})
            patcher.start()
            self.addCleanup(patcher.stop)
            self.addCleanup(self.cleanup)
            if failure == "setup":
                raise RuntimeError("setup fixture")

        def runTest(self) -> None:
            calls.append("call")
            assert os.environ[key] == "active"

        def tearDown(self) -> None:
            calls.append("teardown")
            if failure == "teardown":
                raise RuntimeError("teardown fixture")

        def cleanup(self) -> None:
            calls.append("cleanup")
            if failure == "cleanup":
                raise RuntimeError("cleanup fixture")

    if family == "base":
        monkeypatch.setattr(base.original, "ContractTests", Case)
        unit: Callable[..., None] = base.test_trusted_harness_contract_unit
        arguments: tuple[object, ...] = (tmp_path, monkeypatch, "ContractTests", "runTest")
    else:
        monkeypatch.setattr(host.host_tests, "HostProfileTests", Case)
        unit = host.test_host_profile_contract_unit
        arguments = (tmp_path, monkeypatch, "host", "runTest")
    if failure == "none":
        unit(*arguments)
    else:
        expected: type[Exception] = AssertionError if failure == "cleanup" else RuntimeError
        with pytest.raises(expected):
            unit(*arguments)
    assert os.environ.get(key) == before
    expected_calls = ["setup", "cleanup"] if failure == "setup" else [
        "setup", "call", "teardown", "cleanup",
    ]
    assert calls == expected_calls
