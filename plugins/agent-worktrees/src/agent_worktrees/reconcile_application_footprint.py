"""Application-footprint selector and runtime-root helpers for reconcile."""

from __future__ import annotations

from pathlib import Path


def install_footprint(home: Path) -> str:
    """Return the active install-footprint selector (``"legacy"`` or ``"new"``)."""
    selector = home / ".copilot-extensions" / "install-footprint"
    try:
        value = selector.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return "legacy"
    return "new" if value == "new" else "legacy"


def application_runtime_dir(name: str, home: Path) -> Path:
    """Application-footprint runtime root for a plugin (``~/.copilot-extensions/apps/<name>``)."""
    return home / ".copilot-extensions" / "apps" / name
