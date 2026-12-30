"""Bind the existing co-located runtime loader to its canonical source."""

import ast
from pathlib import Path

import pytest

from promotion_unit_contract import UnitEvidenceError
from release_helper_loaders import dynamic_loads


def test_runtime_source_loader_binds_canonical_primitive() -> None:
    root = Path(__file__).resolve().parents[2]
    relative = "libs/versioned-runtime/versioned_runtime_source.py"
    source = (root / relative).read_text(encoding="utf-8")
    assert dynamic_loads(ast.parse(source), relative) == {
        "libs/versioned-runtime/versioned_runtime.py",
    }
    for before, after in (
        ('"_versioned_runtime.py"', '"../foreign.py"'),
        ('"_versioned_runtime.py"', '"/tmp/foreign.py"'),
        ("from pathlib import Path", "from pathlib import PurePath as Path"),
    ):
        assert before in source
        with pytest.raises(UnitEvidenceError):
            dynamic_loads(ast.parse(source.replace(before, after)), relative)
