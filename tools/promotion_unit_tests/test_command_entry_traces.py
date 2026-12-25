"""Retain the original actor-free entry trace controls in the unit packet."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_path = (
    Path(__file__).resolve().parents[2] / "libs" / "payload-invocation"
    / "tests" / "test_command_entry_trace_units.py"
)
_spec = importlib.util.spec_from_file_location("promotion_original_command_entry_trace_units", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)
entry = _original.entry

_SELECTED = (
    "test_entry_offers_frozen_metadata_without_persistence_or_another_actor",
    "test_failed_offer_keeps_original_exception_and_does_not_replay",
    "test_unqualified_or_foreign_writer_never_starts_an_owner",
    "test_automatic_and_explicit_traces_share_reserved_sequence",
    "test_real_snapshot_admits_entry_outcomes_with_large_routing_context",
    "test_late_writer_settlement_uses_final_counts_without_raising_shutdown_bounds",
)
globals().update({name: getattr(_original, name) for name in _SELECTED})
