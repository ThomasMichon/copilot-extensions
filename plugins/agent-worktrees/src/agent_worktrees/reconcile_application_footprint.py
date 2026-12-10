"""Application-footprint selector and runtime-root helpers for reconcile."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

# Protected connectivity carriers: migration deliberately leaves them on legacy.
SSH_CARRIERS = frozenset({"agent-ssh", "agent-ssh-service"})


def install_footprint(home: Path) -> str:
    """Return the active install-footprint selector (``"legacy"`` or ``"new"``).

    Matches ``worktree_manager.application_footprints.install_footprint``: only a
    missing selector defaults to ``"legacy"``; read errors propagate and unknown
    selector values raise ``ValueError``.
    """
    selector = home / ".copilot-extensions" / "install-footprint"
    try:
        raw = selector.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "legacy"
    value = raw.strip().lower()
    if value not in {"legacy", "new"}:
        raise ValueError(
            f"Unrecognized install-footprint selector value in {selector}: {raw.strip()!r}"
        )
    return value


def is_application_footprint_managed(name: str, home: Path | None = None) -> bool:
    """Return True when ``name`` is managed under ``~/.copilot-extensions/apps``."""
    if name in SSH_CARRIERS:
        return False
    return install_footprint(home or Path.home()) == "new"


def application_runtime_dir(name: str, home: Path) -> Path:
    """Application-footprint runtime root for a plugin (``~/.copilot-extensions/apps/<name>``)."""
    return home / ".copilot-extensions" / "apps" / name


def application_footprint_runtime_diagnostic(
    name: str,
    runtime_env: Mapping[str, str],
    home: Path | None = None,
) -> dict[str, Any] | None:
    """Return a skip diagnostic when selector=new owns ``name`` under apps/."""
    if "COPILOT_EXTENSIONS_CONTEXT" in runtime_env:
        return None
    if not is_application_footprint_managed(name, home):
        return None
    return {
        "service": name,
        "phase": "runtime",
        "reason": "application-footprint-managed",
        "message": (
            f"{name} is managed under the application footprint; "
            "update it via worktree-manager update instead of legacy shell installers"
        ),
    }
