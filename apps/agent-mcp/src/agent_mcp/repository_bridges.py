"""Locate in-repo bridge declarations.

In-repo bridge declarations live with the plugin's other repository-owned
configuration under ``.copilot-extensions/agent-mcp/agents/``. The
``.github/agents/`` location is deprecated and still read as a fallback.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_BRIDGES_DIR = Path(".copilot-extensions") / "agent-mcp" / "agents"
LEGACY_REPO_BRIDGES_DIR = Path(".github") / "agents"
_REPORTED_NOTICES: set[str] = set()


def _report_notice(notice: str) -> None:
    """Write a configuration notice to stderr once per process.

    Stdout may carry the MCP protocol, so notices never go there.
    """
    if notice in _REPORTED_NOTICES:
        return
    _REPORTED_NOTICES.add(notice)
    print(f"[agent-mcp] {notice}", file=sys.stderr)


def _repository_bridge_locations(path: Path) -> tuple[Path, Path, bool] | None:
    """Return ``(canonical, legacy, named_legacy)`` for an in-repo bridge path."""
    if path.suffix.casefold() not in {".yaml", ".yml", ".json"}:
        return None
    parent = path.parent
    if parent.name != "agents":
        return None
    if parent.parent.name == LEGACY_REPO_BRIDGES_DIR.parts[0]:
        root, named_legacy = parent.parent.parent, True
    elif (parent.parent.name == REPO_BRIDGES_DIR.parts[1]
          and parent.parent.parent.name == REPO_BRIDGES_DIR.parts[0]):
        root, named_legacy = parent.parent.parent.parent, False
    else:
        return None
    return root / REPO_BRIDGES_DIR / path.name, root / LEGACY_REPO_BRIDGES_DIR / path.name, named_legacy


def select_repository_bridge(path: Path) -> Path:
    """Prefer the canonical in-repo bridge location over the legacy one.

    A path outside both in-repo locations is returned unchanged.
    """
    locations = _repository_bridge_locations(path)
    if locations is None:
        return path
    canonical, legacy, named_legacy = locations
    canonical_name = (REPO_BRIDGES_DIR / path.name).as_posix()
    legacy_name = (LEGACY_REPO_BRIDGES_DIR / path.name).as_posix()
    if os.path.lexists(canonical):
        if named_legacy:
            _report_notice(f"deprecated --config {legacy_name}; using {canonical_name}")
        return canonical
    if os.path.lexists(legacy):
        _report_notice(f"deprecated {legacy_name}; move it to {canonical_name}")
        return legacy
    return path
