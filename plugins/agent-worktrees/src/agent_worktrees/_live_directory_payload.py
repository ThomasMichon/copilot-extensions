"""Resolve core plugin payloads from a checkout's live directory marketplace or main-marketplace."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from plugin_resolve import (
    PROMOTED_MARKETPLACE_NAME,
    local_marketplace_path,
    read_repo_settings,
)
from plugin_resolve.promoted_override import MAIN_MARKETPLACE_DIR_NAME


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(
        os.path.realpath(right)
    )


def _is_ordinary_entry(path: Path) -> bool:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return False
    return not bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _is_stale_marketplace_cache(path: Path, *, copilot_home: Path) -> bool:
    """True when ``path`` lives under ``<copilot_home>/installed-plugins/copilot-extensions``."""
    try:
        cache_root = (copilot_home / "installed-plugins" / PROMOTED_MARKETPLACE_NAME).resolve(strict=False)
        return path.resolve(strict=False).is_relative_to(cache_root)
    except OSError:
        return False


def _valid_main_marketplace_dir(path: Path) -> bool:
    """Return True when Manager-owned ``main-marketplace`` is an ordinary promoted directory."""
    return (
        os.path.lexists(path)
        and _is_ordinary_entry(path)
        and path.is_dir()
        and not os.path.lexists(path / ".changefiles")
    )


def _targets_main_marketplace(local_mp: Path, main_mp: Path) -> bool:
    norm_local = os.path.normcase(os.path.normpath(os.fspath(local_mp)))
    norm_main = os.path.normcase(os.path.normpath(os.fspath(main_mp)))
    if norm_local == norm_main:
        return True
    try:
        return _same_path(local_mp, main_mp)
    except OSError:
        return False


def local_checkout_marketplace_plugin_dir(
    name: str,
    repo_dir: Path | None = None,
    *,
    home: Path | None = None,
    copilot_home: Path | None = None,
) -> tuple[bool, Path | None]:
    """Return ``(active, plugin_dir)`` from a checkout's live directory marketplace or ``main-marketplace``."""
    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
        return False, None
    from . import reconcile
    from ._promoted_payload import effective_repo_context

    resolved_home = home if home is not None else reconcile._home()
    resolved_copilot = copilot_home if copilot_home is not None else reconcile._copilot_home()
    isolated = not _same_path(resolved_copilot, resolved_home / ".copilot")
    context = repo_dir if repo_dir is not None else (None if isolated else effective_repo_context())
    main_mp = resolved_home / ".copilot-extensions" / MAIN_MARKETPLACE_DIR_NAME
    try:
        from plugin_resolve import load_marketplace, plugin_dir as resolve_plugin_dir

        local_mp = (
            local_marketplace_path(PROMOTED_MARKETPLACE_NAME, read_repo_settings(context), repo_dir=context)
            if context is not None else None
        )
        if local_mp is not None:
            if _targets_main_marketplace(local_mp, main_mp) and not _valid_main_marketplace_dir(local_mp):
                return False, None
            marketplace = load_marketplace(local_mp)
            if marketplace is not None:
                return True, resolve_plugin_dir(marketplace, name)
        if not isolated and getattr(reconcile, "install_footprint", lambda: "legacy")() == "new":
            if _valid_main_marketplace_dir(main_mp):
                marketplace = load_marketplace(main_mp)
                if marketplace is not None:
                    return True, resolve_plugin_dir(marketplace, name)
    except (ImportError, OSError, ValueError):
        return False, None
    return False, None


def local_checkout_plugin_dir(
    name: str, repo_dir: Path | None = None
) -> Path | None:
    """Resolve ``name`` from the checkout's configured local directory marketplace catalog."""
    _, resolved = local_checkout_marketplace_plugin_dir(name, repo_dir)
    return resolved


def resolve_non_override_payload_dir(
    name: str,
    repo_dir: Path | None = None,
    *,
    home: Path | None = None,
    copilot_home: Path | None = None,
) -> tuple[bool, Path | None]:
    """Return ``(removed_from_live_catalog, payload_dir)`` when no promoted override is active."""
    from . import reconcile
    from ._promoted_payload import namespaced_cell_active

    resolved_home = home if home is not None else reconcile._home()
    resolved_copilot = copilot_home if copilot_home is not None else reconcile._copilot_home()
    live_active, live_pdir = local_checkout_marketplace_plugin_dir(
        name, repo_dir, home=resolved_home, copilot_home=resolved_copilot,
    )
    if live_active and not namespaced_cell_active(name):
        if live_pdir is not None:
            return False, live_pdir
        if repo_dir is not None:
            return True, None
        installed = reconcile.core_installed_payload_dir(name)
        if installed is not None and _is_stale_marketplace_cache(installed, copilot_home=resolved_copilot):
            return True, None
        return False, installed
    return False, reconcile.core_installed_payload_dir(name)
