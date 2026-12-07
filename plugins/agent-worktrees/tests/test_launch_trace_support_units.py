"""Plugin-suite entry for a test module Main releases with the promotion packet.

Main omits this plugin's tests, so the canonical module lives at
`tools/promotion_unit_originals/agent_worktrees_launch_trace_support_units.py` where the candidate unit packet can execute it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_path = Path(__file__).resolve().parents[3] / "tools/promotion_unit_originals/agent_worktrees_launch_trace_support_units.py"
_spec = importlib.util.spec_from_file_location("original_agent_worktrees_launch_trace_support_units", _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _original
_spec.loader.exec_module(_original)
globals().update({
    name: value for name, value in vars(_original).items()
    if not (name.startswith("__") and name.endswith("__"))
})
