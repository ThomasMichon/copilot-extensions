"""Export pure scalar-lexing regressions from the canonical bootstrap reader."""
from __future__ import annotations

import importlib.util
from pathlib import Path

_path = (
    Path(__file__).resolve().parents[1]
    / "promotion_unit_originals/agent_index_bootstrap_yaml.py"
)
_spec = importlib.util.spec_from_file_location("promotion_bootstrap_yaml_units", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_original)

_SELECTED = (
    "test_fallback_keeps_quotes_inside_plain_keys_and_values",
    "test_fallback_keeps_plain_quotes_in_sequences_and_comment_boundaries",
    "test_fallback_still_rejects_unterminated_quoted_scalars",
)
globals().update({name: getattr(_original, name) for name in _SELECTED})
