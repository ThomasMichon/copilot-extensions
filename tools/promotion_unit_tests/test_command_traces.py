"""Retain the original actor-free command trace controls in the unit packet."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_path = (
    Path(__file__).resolve().parents[2] / "libs" / "payload-invocation"
    / "tests" / "test_command_trace_units.py"
)
_spec = importlib.util.spec_from_file_location("promotion_original_command_trace_units", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)
trace_owner = _original.trace_owner

_SELECTED = (
    "test_trace_preserves_observed_scope_links_order_and_safe_cause",
    "test_invalid_trace_never_reaches_persistence",
    "test_failed_trace_is_not_replayed_or_hidden_by_later_sequence",
    "test_filtered_trace_discovery_bounds_mixed_history_without_maintenance",
    "test_nonblocking_trace_custody_has_no_retry_under_contention",
    "test_warning_sink_covers_recorder_and_storage_failures",
    "test_invalid_lock_wait_never_initializes_storage",
)
globals().update({name: getattr(_original, name) for name in _SELECTED})
