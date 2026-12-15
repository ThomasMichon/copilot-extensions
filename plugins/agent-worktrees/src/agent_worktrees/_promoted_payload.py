"""Resolve core plugin payloads from an active promoted-footprint marketplace override."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

from plugin_resolve import (
    PromotedMarketplaceOverride,
    resolve_promoted_marketplace_override,
)
from plugin_resolve.promoted_override import (
    OVERRIDE_ENV,
    configured_promoted_footprint_root,
    hold_promoted_footprint_read_lease,
)


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(
        os.path.realpath(right)
    )


def resolve_active_promoted_marketplace(
    *, home: Path, copilot_home: Path
) -> PromotedMarketplaceOverride | None:
    """Return the validated promoted marketplace override for this context, or ``None``.

    Honors ``COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT`` unconditionally; honors the
    user-profile override/lease under ``<home>/.copilot-extensions`` only when
    ``copilot_home`` matches ``<home>/.copilot`` so isolated ``COPILOT_HOME``
    environments and tests never inherit an ambient host override. Acquires the
    shared read lease around validation so concurrent promotions never race.
    """
    if not os.environ.get(OVERRIDE_ENV) and not _same_path(copilot_home, home / ".copilot"):
        return None
    suite_root = home / ".copilot-extensions"
    configured_root = configured_promoted_footprint_root(root=suite_root)
    if configured_root is not None:
        with hold_promoted_footprint_read_lease(configured_root):
            return resolve_promoted_marketplace_override(root=suite_root)
    return resolve_promoted_marketplace_override(root=suite_root)


def promoted_payload_dir(
    name: str, *, home: Path, copilot_home: Path
) -> tuple[bool, Path | None]:
    """Return ``(override_active, plugin_dir)`` for ``name``.

    When an override is active, returns ``(True, override.plugin_dir(name))`` so
    callers never silently fall back to a stale ``~/.copilot/installed-plugins``
    copy if ``name`` is absent from the promoted marketplace.
    """
    override = resolve_active_promoted_marketplace(home=home, copilot_home=copilot_home)
    if override is None:
        return False, None
    return True, override.plugin_dir(name)


def installed_payload_dir(
    name: str, *, home: Path, copilot_home: Path, marketplace: str
) -> Path | None:
    """Locate an installed plugin payload (promoted override, marketplace, or _direct)."""
    import json

    active, promoted = promoted_payload_dir(name, home=home, copilot_home=copilot_home)
    if active and promoted is not None:
        return promoted
    if not active:
        mkt = copilot_home / "installed-plugins" / marketplace / name
        if (mkt / "plugin.json").is_file():
            return mkt
    direct = copilot_home / "installed-plugins" / "_direct"
    if direct.is_dir():
        for entry in sorted(direct.iterdir()):
            manifest = entry / "plugin.json"
            if not manifest.is_file():
                continue
            try:
                data = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                continue
            if isinstance(data, dict) and data.get("name") == name:
                return entry
    return None


def core_installed_payload_dir(
    name: str, *, home: Path, copilot_home: Path, marketplace: str
) -> Path | None:
    """Locate only the canonical copilot-extensions marketplace payload."""
    active, promoted = promoted_payload_dir(name, home=home, copilot_home=copilot_home)
    if active:
        return promoted
    payload = copilot_home / "installed-plugins" / marketplace / name
    return payload if (payload / "plugin.json").is_file() else None


def find_installed_worktrees_plugin_dir(
    *, home: Path, copilot_home: Path, marketplace: str
) -> Path | None:
    """Locate the agent-worktrees plugin (promoted override or Copilot CLI install tree)."""
    import json

    active, promoted = promoted_payload_dir(
        "agent-worktrees", home=home, copilot_home=copilot_home
    )
    if active:
        return promoted
    plugins_root = copilot_home / "installed-plugins"
    candidate = plugins_root / marketplace / "agent-worktrees"
    if candidate.is_dir() and (candidate / "plugin.json").exists():
        return candidate
    direct = plugins_root / "_direct"
    if direct.is_dir():
        for entry in direct.iterdir():
            if entry.is_dir() and "agent-worktrees" in entry.name and (entry / "plugin.json").exists():
                return entry
    if plugins_root.is_dir():
        for pj in plugins_root.rglob("plugin.json"):
            try:
                data = json.loads(pj.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("name") == "agent-worktrees":
                    return pj.parent
            except (OSError, UnicodeError, ValueError):
                continue
    return None


def resolve_update_plugin_dir(
    finder: Callable[[], Path | None],
) -> tuple[Path | None, str | None]:
    """Invoke ``finder`` and translate ``PromotedOverrideError`` to an error string."""
    from plugin_resolve import PromotedOverrideError

    try:
        return finder(), None
    except PromotedOverrideError as error:
        return None, f"Promoted-footprint override error: {error}"
