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


def _cli_home(value: Path | str | None) -> Path:
    # One normalized identity for every settings and payload read.
    return Path(value or Path.home() / ".copilot").expanduser().resolve()


def _containing_checkout(directory: Path) -> Path | None:
    # Walk the target's parents: a symlinked subdirectory must not hide its checkout.
    directory = directory.resolve()
    for candidate in (directory, *directory.parents):
        if (candidate / ".git").exists():
            return candidate
    # Outside a checkout no project settings apply.
    return None


def _require_effective_source(home: Path, checkout: Path, source: str, root: Path) -> None:
    from dataclasses import replace
    from dropin_registry import ScanAuthority
    from plugin_activation import PluginStateError, current_declarations, declared_payload_roots
    from plugin_resolve import RepoPluginSettings

    declared = current_declarations(
        home=Path.home(), project_root=checkout, copilot_home=home,
        plugin_names=("agent-remote-driver",),
    )
    if declared.authority is ScanAuthority.INDETERMINATE:
        raise ValueError("Global Driver activation has uncertain merged declarations")
    # The settings are read again here; a change since the first read must not pass.
    enabled = {
        item for item in declared.settings.enabled_sources()
        if item.split("@", 1)[0] == "agent-remote-driver"
    }
    # The session extension loads from user-global activation; checkout enablement
    # of the same source cannot substitute for it.
    user_enabled = {
        item for item, value in declared.user_enabled.items()
        if value is True and item.split("@", 1)[0] == "agent-remote-driver"
    }
    if enabled != {source} or user_enabled != {source}:
        raise ValueError("Global Driver activation changed between settings reads")
    _, marketplace = source.split("@", 1)
    if marketplace not in declared.settings.marketplaces:
        # No declaration anywhere: the resolver's verified installed root stands.
        return
    scoped = replace(declared, settings=RepoPluginSettings(
        enabled={source: True}, marketplaces=declared.settings.marketplaces,
    ))
    try:
        effective = declared_payload_roots(scoped, home=Path.home(), copilot_home=home)[source]
    except PluginStateError as error:
        raise ValueError("Global Driver activation has an invalid merged source") from error
    if effective is None or not _same_directory(effective, root):
        raise ValueError("Global Driver activation differs from the checkout's effective source")


def selected_global_root(
    copilot_home: Path | None = None, launch_directory: Path | None = None,
) -> Path:
    """Resolve one unambiguous enabled global Driver in the selected CLI home.

    A launch directory also applies its containing checkout's own settings
    overrides and merged marketplace declarations, without scanning other
    registered projects.
    """
    from dropin_registry import EntryStatus, ScanAuthority
    from plugin_activation import resolve_active_plugins

    home = _cli_home(copilot_home or os.environ.get("COPILOT_HOME"))
    checkout = _containing_checkout(launch_directory) if launch_directory else None
    report = resolve_active_plugins(
        copilot_home=home, include_projects=False, plugin_names=("agent-remote-driver",),
        project_root=checkout,
    )
    if report.authority is not ScanAuthority.COMPLETE or len(report.decisions) != 1:
        raise ValueError("Global Driver activation is absent, uncertain or ambiguous")
    decision = next(iter(report.decisions.values()))
    if (
        decision.status is not EntryStatus.ACTIVE or report.findings
        or decision.value is None or "global" not in decision.value.scopes
        or not set(decision.value.scopes) <= {"global", "project:current"}
        # A checkout scan does not inherit global marketplaces, so it may report a
        # second root for the same source; the merged-source check below decides.
        or (checkout is None and len(decision.value.roots) != 1)
    ):
        raise ValueError("Global Driver activation is not an authoritative active selection")
    root = decision.value.root_for_scope("global")
    if root is None:
        raise ValueError("Global Driver activation has no selected global root")
    if checkout is not None:
        _require_effective_source(home, checkout, decision.value.source, root)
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
    if not Path(supplied).is_absolute():
        raise ValueError("Global Driver selection requires an absolute original plugin root")
    home = _cli_home(environment.get("COPILOT_HOME"))
    cwd = selection.get("cwd")
    launch_directory = Path(cwd) if isinstance(cwd, str) and cwd else Path(os.getcwd())
    if not launch_directory.is_absolute() or not launch_directory.is_dir():
        raise ValueError("Global Driver activation requires an existing launch directory")
    if not _same_directory(Path(supplied), selected_global_root(home, launch_directory)):
        raise ValueError("Global Driver activation differs from the original selected generation")
