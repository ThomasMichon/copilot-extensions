"""Export the unchanged original fixture-based construction-inventory class."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_path = Path(__file__).resolve().parents[1] / "test_construction_inventory.py"
_spec = importlib.util.spec_from_file_location("promotion_original_construction_inventory", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)

ConstructionInventoryTests = _original.ConstructionInventoryTests
PROMOTION_UNIT_EXCLUSIONS = {
    "ConstructionInventoryTests::test_real_cli_uses_the_tracked_tree_and_refuses_an_unclassified_project":
        "runs the real CLI in a subprocess",
    **dict.fromkeys(
        (
            "ConstructionInventoryTests::test_additional_project_declarations_refuse_missing_duplicate_or_escaping_paths",
            "ConstructionInventoryTests::test_base_and_additional_project_ownership_cannot_depend_on_marketplace_order",
            "ConstructionInventoryTests::test_duplicate_plugin_name_or_source_refuses_inventory",
            "ConstructionInventoryTests::test_invalid_missing_or_computed_standalone_roster_is_refused",
            "ConstructionInventoryTests::test_invalid_source_and_project_paths_are_refused",
        ),
        "unittest subTest reports repeat the call phase, which unit evidence admits once per case",
    ),
}
