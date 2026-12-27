"""State-home selection shared by all MCP consumers."""

from __future__ import annotations

import os
from pathlib import Path

def default_home_dir() -> Path:
    """Return the absolute selected data home without creating it.

    Explicit paths retain their existing literal, launch-directory meaning.
    ``AGENT_MCP_INSTALL_DIR`` selects runtime code, not the data home.
    """
    raw = os.environ.get("AGENT_MCP_HOME")
    if raw:
        return Path(os.path.abspath(raw))
    from agent_procutil.footprint import peer_root

    return Path(os.path.abspath(peer_root("agent-mcp", respect_env=False, strict=True)))
