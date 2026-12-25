"""Export the original actor-free Vault observation presentation controls."""

from __future__ import annotations

import importlib.util
from pathlib import Path

_path = (
    Path(__file__).resolve().parents[1]
    / "promotion_unit_originals/agent_vault_cache_observation_contract.py"
)
_spec = importlib.util.spec_from_file_location("promotion_vault_cache_observation", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_original)

_SELECTED = (
    "test_boolean_or_effectful_peer_advertisement_cannot_enable_observation",
    "test_unknown_predicates_and_untrusted_output_do_not_become_negative_evidence",
    "test_incomplete_or_unbound_snapshot_never_claims_qualification",
)
globals().update({name: getattr(_original, name) for name in _SELECTED})
