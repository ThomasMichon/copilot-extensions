"""UTF-8 console output without replacing caller-owned streams."""

from __future__ import annotations

import sys


def configure_utf8_stdio() -> None:
    """Reconfigure supported streams while preserving redirected adapters."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
