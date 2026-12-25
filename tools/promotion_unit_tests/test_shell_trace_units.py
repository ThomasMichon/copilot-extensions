"""Admit the original actor-free shell setup trace controls."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_path = (
    Path(__file__).resolve().parents[2] / "libs" / "update-telemetry"
    / "tests" / "test_shell_trace_units.py"
)
_spec = importlib.util.spec_from_file_location("promotion_original_shell_trace_units", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)
shell = _original.shell

_SELECTED = (
    "test_setup_trace_keeps_scope_outcomes_not_child_output",
    "test_action_labels_and_protocol_numbers_are_not_archived",
    "test_trace_failure_preserves_formatter_result",
    "test_recovered_writer_keeps_prior_loss_visible",
    "test_optional_provider_support_is_visible_without_changing_primary_behavior",
    "test_no_launch_context_does_not_import_or_start_trace",
    "test_invalid_launch_identity_is_not_imported_or_echoed",
)
globals().update({name: getattr(_original, name) for name in _SELECTED})
