"""Verify explicit global connector selections against the CLI's actual state."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path


def _same_directory(left: Path, right: Path) -> bool:
    try:
        return left.is_absolute() and right.is_absolute() and left.samefile(right)
    except OSError:
        return False


def selected_global_root(
    home: Path | None = None, launch_directory: Path | None = None,
) -> Path:
    """Resolve one unambiguous enabled global Driver in the selected CLI home.

    A launch directory also applies that checkout's own settings overrides,
    without scanning other registered projects.
    """
    from dropin_registry import EntryStatus, ScanAuthority
    from plugin_activation import resolve_active_plugins

    home = home or Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")
    report = resolve_active_plugins(
        copilot_home=home, include_projects=False, plugin_names=("agent-remote-driver",),
        project_root=launch_directory,
    )
    if report.authority is not ScanAuthority.COMPLETE or len(report.decisions) != 1:
        raise ValueError("Global Driver activation is absent, uncertain or ambiguous")
    decision = next(iter(report.decisions.values()))
    if (
        decision.status is not EntryStatus.ACTIVE or report.findings
        or decision.value is None or "global" not in decision.value.scopes
        or not set(decision.value.scopes) <= {"global", "project:current"}
        or len(decision.value.roots) != 1
    ):
        raise ValueError("Global Driver activation is not an authoritative active selection")
    root = decision.value.root_for_scope("global")
    if root is None:
        raise ValueError("Global Driver activation has no selected global root")
    return root


def require_selected_global(environment: Mapping[str, str]) -> None:
    """Refuse a retained global selection that no longer matches CLI activation."""
    raw = environment.get("COPILOT_DRIVER_NATIVE_CONNECTOR")
    if not raw:
        return
    try:
        selection = json.loads(raw)
    except ValueError:
        return
    if not isinstance(selection, dict) or selection.get("contract") != "driver-global-v1":
        return
    supplied = selection.get("driverPluginRoot")
    if not isinstance(supplied, str) or not supplied:
        raise ValueError("Global Driver selection requires its original plugin root")
    home = Path(environment.get("COPILOT_HOME") or Path.home() / ".copilot")
    cwd = selection.get("cwd")
    launch_directory = Path(cwd) if isinstance(cwd, str) and cwd else Path(os.getcwd())
    if not launch_directory.is_absolute() or not launch_directory.is_dir():
        raise ValueError("Global Driver activation requires an existing launch directory")
    if not _same_directory(Path(supplied), selected_global_root(home, launch_directory)):
        raise ValueError("Global Driver activation differs from the original selected generation")
