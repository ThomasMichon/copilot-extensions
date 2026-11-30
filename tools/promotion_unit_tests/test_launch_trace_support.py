"""Retain the original actor-free selected-provider launch controls."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_path = (
    Path(__file__).resolve().parents[2] / "plugins" / "agent-worktrees"
    / "tests" / "test_launch_trace_support_units.py"
)
_spec = importlib.util.spec_from_file_location("promotion_original_launch_trace_support", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)
owners = _original.owners

_SELECTED = (
    "test_native_support_uses_selected_resources_without_staging",
    "test_missing_old_or_zipped_provider_degrades_without_replacing_launch",
    "test_real_json_writer_and_interactive_plan_adapter_share_metadata",
    "test_nonlaunch_output_never_probes_optional_provider",
)
globals().update({name: getattr(_original, name) for name in _SELECTED})
