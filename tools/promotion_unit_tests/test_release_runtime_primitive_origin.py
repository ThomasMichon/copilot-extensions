"""Bind the existing co-located runtime loader to its canonical source."""

import ast
from pathlib import Path

import pytest
from promotion_release_helpers import helper_closure
from promotion_unit_contract import UnitEvidenceError
from release_helper_loaders import dynamic_loads


ROOT = Path(__file__).resolve().parents[2]
RUNTIME = "libs/versioned-runtime/"


def test_runtime_source_closure_includes_native_components() -> None:
    sources, decisions = helper_closure(ROOT, entrypoints=("versioned_runtime_source",))
    assert {
        RUNTIME + "versioned_runtime.py",
        RUNTIME + "versioned_runtime_construction.py",
        RUNTIME + "versioned_runtime_leases.py",
        RUNTIME + "versioned_runtime_publication.py",
        "libs/installation-context/installation_context.py",
        "libs/installation-context/_installation_context_runtime_slot_ownership.py",
        "libs/installer-engine/installer_engine_footprint.py",
    } <= sources
    assert RUNTIME + "versioned_runtime_leases.py" in decisions


def test_runtime_source_loader_docstring_does_not_pin_origin() -> None:
    relative = RUNTIME + "versioned_runtime_source.py"
    source = (ROOT / relative).read_text(encoding="utf-8")
    changed = source.replace("Load the single explicit primitive", "Load the canonical primitive")
    assert changed != source
    assert RUNTIME + "versioned_runtime.py" in dynamic_loads(ast.parse(changed), relative)


@pytest.mark.parametrize(("relative", "before", "after"), [
    (RUNTIME + "versioned_runtime_source.py", '"_versioned_runtime.py"', '"../foreign.py"'),
    (RUNTIME + "versioned_runtime_source.py", "from pathlib import Path", "from pathlib import PurePath as Path"),
    (RUNTIME + "versioned_runtime.py", 'name + ".py"', '"/tmp/foreign.py"'),
    (RUNTIME + "versioned_runtime.py", "read_source.read_bytes()", "unqualified.read_bytes()"),
    (RUNTIME + "versioned_runtime.py", "def _runtime_component", "compile = None\n\n\ndef _runtime_component"),
    (RUNTIME + "versioned_runtime_construction.py", "source = Path(__file__).resolve().parent.parent /",
     'source = Path("/tmp") /'),
    (RUNTIME + "versioned_runtime_publication.py", 'Path(__file__).with_name("versioned_runtime_leases.py")',
     'Path("/tmp/foreign.py")'),
    ("libs/installation-context/installation_context.py", '"_installation_context_runtime_slot_ownership.py"',
     '"../unqualified.py"'),
    ("libs/installation-context/installation_context.py", "\n_load_fragments()\n",
     "\nif True:\n    _FRAGMENT_FILES = ()\n_load_fragments()\n"),
])
def test_native_loader_rejects_unqualified_read_origin(relative: str, before: str, after: str) -> None:
    source = (ROOT / relative).read_text(encoding="utf-8")
    assert before in source
    with pytest.raises(UnitEvidenceError):
        dynamic_loads(ast.parse(source.replace(before, after)), relative)
