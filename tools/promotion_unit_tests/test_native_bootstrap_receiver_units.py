"""Export the actor-free paired bootstrap protocol and immutable clock controls."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

_root = Path(__file__).resolve().parents[2]
_source = str(_root / "libs" / "agent-procutil" / "src")
if _source not in sys.path:
    sys.path.insert(0, _source)
_path = _root / "libs/agent-procutil/tests/test_daemon_instance_bootstrap.py"
_spec = importlib.util.spec_from_file_location("promotion_native_bootstrap_receiver", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)

_SELECTED = (
    "native_record",
    "test_native_clock_survives_prepared_handoff_and_wall_clock_rollback",
    "test_partial_or_malformed_native_receiver_refuses",
    "test_native_renewal_never_revives_expiry_or_changes_original_hard_bound",
    "test_finite_bootstrap_is_not_a_production_daemon_ttl",
    "test_record_descriptor_is_settled_when_stream_adoption_fails",
    "test_native_production_control_is_not_renewed_by_a_test_owner",
    "test_collection_cannot_reclassify_a_native_control_as_a_resident",
    "test_native_owner_renews_before_either_lease_clock_expires",
    "test_handoff_validation_never_creates_a_runtime_anchor",
    "test_paired_shell_handoff_keeps_instance_and_contains_before_prepared_publication",
)
globals().update({name: getattr(_original, name) for name in _SELECTED})
