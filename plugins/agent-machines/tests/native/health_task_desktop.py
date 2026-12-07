"""Plugin-suite import name for a helper Main releases with the promotion packet.

Main omits this plugin's tests, so the canonical helper lives at
`tools/promotion_unit_originals/agent_machines_health_task_desktop.py`; this alias keeps `import health_task_desktop` working.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_path = Path(__file__).resolve().parents[4] / "tools/promotion_unit_originals/agent_machines_health_task_desktop.py"
_spec = importlib.util.spec_from_file_location(__name__, _path)
assert _spec is not None and _spec.loader is not None
_original = importlib.util.module_from_spec(_spec)
sys.modules[__name__] = _original
_spec.loader.exec_module(_original)
