"""Resolve core plugin payloads from an active promoted-footprint marketplace override."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import ParamSpec, TypeVar

from plugin_resolve import (
    PromotedMarketplaceOverride,
    PromotedOverrideError,
    resolve_promoted_marketplace_override,
)
from plugin_resolve.promoted_override import (
    OVERRIDE_DISABLE_ENV,
    OVERRIDE_ENV,
    configured_promoted_footprint_root,
    hold_promoted_footprint_read_lease,
)

_P = ParamSpec("_P")
_R = TypeVar("_R")


@dataclass(frozen=True)
class _ScopeKey:
    home: str
    copilot_home: str
    override_env: str
    disable_env: str


@dataclass(frozen=True)
class _ScopeEntry:
    key: _ScopeKey
    active: bool
    override: PromotedMarketplaceOverride | None


_ACTIVE_SCOPE: contextvars.ContextVar[_ScopeEntry | None] = contextvars.ContextVar(
    "agent_worktrees_promoted_marketplace_scope", default=None
)


def _norm_path(path: Path) -> str:
    return os.path.normcase(os.path.realpath(path))


def _same_path(left: Path, right: Path) -> bool:
    return _norm_path(left) == _norm_path(right)


def _current_scope_key(*, home: Path, copilot_home: Path) -> _ScopeKey:
    return _ScopeKey(
        home=_norm_path(home),
        copilot_home=_norm_path(copilot_home),
        override_env=os.environ.get(OVERRIDE_ENV, ""),
        disable_env=os.environ.get(OVERRIDE_DISABLE_ENV, ""),
    )


@contextlib.contextmanager
def promoted_marketplace_scope(
    *, home: Path, copilot_home: Path
) -> Iterator[PromotedMarketplaceOverride | None]:
    """Hold the shared promoted-footprint read lease and reuse one validated mapping.

    Reuses an already-active enclosing scope for the same ``(home, copilot_home,
    env)`` key with zero extra filesystem work. Honors
    ``COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT`` unconditionally; honors the
    user-profile override/lease under ``<home>/.copilot-extensions`` only when
    ``copilot_home`` matches ``<home>/.copilot`` so isolated ``COPILOT_HOME``
    environments and tests never inherit an ambient host override.
    """
    key = _current_scope_key(home=home, copilot_home=copilot_home)
    existing = _ACTIVE_SCOPE.get()
    if existing is not None and existing.key == key:
        yield existing.override
        return

    if not key.override_env and not _same_path(copilot_home, home / ".copilot"):
        token = _ACTIVE_SCOPE.set(_ScopeEntry(key=key, active=False, override=None))
        try:
            yield None
        finally:
            _ACTIVE_SCOPE.reset(token)
        return

    suite_root = home / ".copilot-extensions"
    configured_root = configured_promoted_footprint_root(root=suite_root)
    with contextlib.ExitStack() as stack:
        if configured_root is not None:
            stack.enter_context(hold_promoted_footprint_read_lease(configured_root))
        override = resolve_promoted_marketplace_override(root=suite_root)
        token = _ACTIVE_SCOPE.set(
            _ScopeEntry(key=key, active=override is not None, override=override)
        )
        try:
            yield override
        finally:
            _ACTIVE_SCOPE.reset(token)


def run_with_promoted_marketplace_scope(
    fn: Callable[[], int], *, home: Path, copilot_home: Path
) -> int:
    """Run ``fn`` under ``promoted_marketplace_scope``, failing closed cleanly on errors."""
    from . import output

    try:
        with promoted_marketplace_scope(home=home, copilot_home=copilot_home):
            return fn()
    except PromotedOverrideError as error:
        output.err(f"Promoted-footprint override error: {error}")
        return 1


def scoped_promoted_marketplace(
    home_fn: Callable[[], Path], copilot_home_fn: Callable[[], Path]
) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Decorate a multi-plugin operation so it leases and validates the override once."""
    def decorator(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        @functools.wraps(fn)
        def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            with promoted_marketplace_scope(home=home_fn(), copilot_home=copilot_home_fn()):
                return fn(*args, **kwargs)

        return wrapper

    return decorator


def resolve_active_promoted_marketplace(
    *, home: Path, copilot_home: Path
) -> PromotedMarketplaceOverride | None:
    """Return the validated promoted marketplace override for this context, or ``None``."""
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home) as override:
        return override


def promoted_payload_dir(
    name: str, *, home: Path, copilot_home: Path
) -> tuple[bool, Path | None]:
    """Return ``(override_active, plugin_dir)`` for ``name``.

    When an override is active, returns ``(True, override.plugin_dir(name))`` so
    callers never silently fall back to a stale ``~/.copilot/installed-plugins``
    copy if ``name`` is absent from the promoted marketplace.
    """
    key = _current_scope_key(home=home, copilot_home=copilot_home)
    existing = _ACTIVE_SCOPE.get()
    if existing is not None and existing.key == key:
        if not existing.active or existing.override is None:
            return False, None
        return True, existing.override.plugin_dir(name)
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home) as override:
        if override is None:
            return False, None
        return True, override.plugin_dir(name)


def installed_payload_dir(
    name: str, *, home: Path, copilot_home: Path, marketplace: str
) -> Path | None:
    """Locate an installed plugin payload (promoted override, marketplace, or _direct)."""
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


def expected_core_payload_dir(
    name: str, *, home: Path, copilot_home: Path, marketplace: str
) -> Path | None:
    """Return the authoritative core payload path for cell-eligibility validation."""
    active, promoted = promoted_payload_dir(name, home=home, copilot_home=copilot_home)
    if active:
        return promoted
    return copilot_home / "installed-plugins" / marketplace / name


def find_installed_worktrees_plugin_dir(
    *, home: Path, copilot_home: Path, marketplace: str
) -> Path | None:
    """Locate the agent-worktrees plugin (promoted override or Copilot CLI install tree)."""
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
