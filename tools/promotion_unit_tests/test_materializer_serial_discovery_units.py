"""Export the original discovery matrix; the packet selects serial cases."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_path = Path(__file__).resolve().parents[1] / "test_materialize_main.py"
_spec = importlib.util.spec_from_file_location("promotion_original_materializer_serial_discovery_units", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)

PROMOTION_UNIT_EXCLUSIONS = {
    "test_file_pointer_discovery_preserves_full_scan_and_caller_context[False-True-61]": 'starts worker threads; the packet keeps the serial case',
    "test_file_pointer_discovery_preserves_full_scan_and_caller_context[True-True-61]": 'starts worker threads; the packet keeps the serial case',
}
_SELECTED = (
    "test_file_pointer_discovery_preserves_full_scan_and_caller_context",
)
for _name in _SELECTED:
    assert _name not in globals(), f"duplicate original serial-discovery control: {_name}"
    globals()[_name] = getattr(_original, _name)
