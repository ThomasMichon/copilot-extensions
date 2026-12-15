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
    PROMOTED_MARKETPLACE_NAME,
    PromotedMarketplaceOverride,
    PromotedOverrideError,
    local_marketplace_path,
    read_repo_settings,
)
from plugin_resolve.promoted_override import (
    LOCAL_MANIFEST_NAME,
    OVERRIDE_DISABLE_ENV,
    OVERRIDE_ENV,
    resolve_leased_promoted_marketplace_override,
)

_P = ParamSpec("_P")
_R = TypeVar("_R")


@dataclass(frozen=True)
class _ScopeKey:
    home: str
    copilot_home: str
    repo_dir: str
    override_env: str
    disable_env: str


@dataclass
class _ScopeEntry:
    key: _ScopeKey
    active: bool
    override: PromotedMarketplaceOverride | None
    machine_override: PromotedMarketplaceOverride | None = None
    leases: contextlib.ExitStack | None = None
    external_overrides: dict[str, PromotedMarketplaceOverride] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.external_overrides is None:
            self.external_overrides = {}


_ACTIVE_SCOPE: contextvars.ContextVar[_ScopeEntry | None] = contextvars.ContextVar(
    "agent_worktrees_promoted_marketplace_scope", default=None
)


def _lexical_path(path: Path) -> str:
    """Filesystem-free normalized path string for fast active-scope cache lookups."""
    return os.path.normcase(os.path.normpath(os.fspath(path)))


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(
        os.path.realpath(right)
    )


def _current_scope_key(
    *, home: Path, copilot_home: Path, repo_dir: Path | None = None
) -> _ScopeKey:
    return _ScopeKey(
        home=_lexical_path(home),
        copilot_home=_lexical_path(copilot_home),
        repo_dir=_lexical_path(repo_dir) if repo_dir is not None else "",
        override_env=os.environ.get(OVERRIDE_ENV, ""),
        disable_env=os.environ.get(OVERRIDE_DISABLE_ENV, ""),
    )


def _is_ledger_owned_overlay(
    repo_dir: Path, local_mp: Path, *, suite_root: Path
) -> bool:
    """Return True when ``local_mp`` matches a ledger-owned stamp (not an operator edit)."""
    from . import promoted_footprint_overlay as pfo

    try:
        entries = pfo._load_ledger_unlocked(pfo.ledger_path(suite_root))
        settings_path = repo_dir / pfo._SETTINGS_REL
        entry = entries.get(pfo._normalize_key(settings_path))
    except (OSError, ValueError, pfo.PromotedFootprintOverlayError):
        return False
    if not isinstance(entry, dict):
        return False
    value = entry.get("value")
    source = value.get("source") if isinstance(value, dict) else None
    recorded = source.get("path") if isinstance(source, dict) else None
    if not isinstance(recorded, str) or not recorded:
        return False
    recorded_path = Path(recorded).expanduser()
    if not recorded_path.is_absolute():
        recorded_path = (repo_dir / recorded_path).resolve(strict=False)
    return _lexical_path(recorded_path) == _lexical_path(local_mp) or _same_path(
        recorded_path, local_mp
    )


def _external_repo_marketplace(
    repo_dir: Path, active: PromotedMarketplaceOverride, *, suite_root: Path
) -> Path | None:
    """Return an operator-selected repo local marketplace differing from ``active``, if any."""
    try:
        repo_settings = read_repo_settings(repo_dir)
    except (OSError, ValueError):
        return None
    local_mp = local_marketplace_path(
        PROMOTED_MARKETPLACE_NAME, repo_settings, repo_dir=repo_dir
    )
    if local_mp is None:
        return None
    try:
        if _same_path(local_mp, active.marketplace_dir):
            return None
    except OSError:
        pass
    if _is_ledger_owned_overlay(repo_dir, local_mp, suite_root=suite_root):
        return None
    return local_mp


def _external_promoted_root(marketplace_dir: Path) -> Path:
    """Map an external local marketplace path to its candidate promoted footprint root."""
    if marketplace_dir.name == "marketplace":
        if os.path.lexists(marketplace_dir.parent / LOCAL_MANIFEST_NAME):
            return marketplace_dir.parent
        gen_parent = marketplace_dir.parent.parent
        if (
            gen_parent.name == "generations"
            and os.path.lexists(gen_parent.parent / LOCAL_MANIFEST_NAME)
        ):
            return gen_parent.parent
    return marketplace_dir


@contextlib.contextmanager
def promoted_marketplace_scope(
    *, home: Path, copilot_home: Path, repo_dir: Path | None = None
) -> Iterator[PromotedMarketplaceOverride | None]:
    """Hold the shared promoted-footprint read lease and reuse one validated mapping.

    Reuses an already-active enclosing scope for the same ``(home, copilot_home,
    repo_dir, env)`` key (or any enclosing scope when ``repo_dir`` is omitted)
    with zero extra filesystem work. Delegates locking and post-lock selection
    rechecks to ``resolve_leased_promoted_marketplace_override``. When ``repo_dir``
    selects an external local marketplace outside the machine promoted footprint,
    leases and validates that external promoted target or fails closed on mismatch.
    """
    key = _current_scope_key(home=home, copilot_home=copilot_home, repo_dir=repo_dir)
    existing = _ACTIVE_SCOPE.get()
    if existing is not None and (
        existing.key == key
        or (
            repo_dir is None
            and existing.key.home == key.home
            and existing.key.copilot_home == key.copilot_home
            and existing.key.override_env == key.override_env
            and existing.key.disable_env == key.disable_env
        )
    ):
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
    parent_leases = (
        existing.leases
        if existing is not None
        and existing.leases is not None
        and existing.key.home == key.home
        and existing.key.copilot_home == key.copilot_home
        and existing.key.override_env == key.override_env
        and existing.key.disable_env == key.disable_env
        else None
    )
    parent_externals = (
        existing.external_overrides
        if existing is not None and parent_leases is not None
        else None
    )
    with contextlib.ExitStack() as local_stack:
        lease_stack = parent_leases if parent_leases is not None else local_stack
        externals = parent_externals if parent_externals is not None else {}
        if existing is not None and parent_leases is not None:
            machine_override = existing.machine_override
        else:
            machine_override = lease_stack.enter_context(
                resolve_leased_promoted_marketplace_override(root=suite_root)
            )
        override = machine_override
        if override is not None and repo_dir is not None:
            external = _external_repo_marketplace(repo_dir, override, suite_root=suite_root)
            if external is not None:
                machine_root = override.footprint_root
                candidate_root = _external_promoted_root(external)
                ext_key = _lexical_path(candidate_root)
                resolved_external = externals.get(ext_key)
                if resolved_external is None:
                    try:
                        resolved_external = lease_stack.enter_context(
                            resolve_leased_promoted_marketplace_override(
                                explicit=candidate_root, root=suite_root
                            )
                        )
                    except PromotedOverrideError as exc:
                        raise PromotedOverrideError(
                            f"Repository {repo_dir} selects external local marketplace "
                            f"{external} outside active promoted footprint "
                            f"{machine_root}: {exc}"
                        ) from exc
                    if resolved_external is not None:
                        externals[ext_key] = resolved_external
                if resolved_external is None or not _same_path(
                    resolved_external.marketplace_dir, external
                ):
                    actual = (
                        resolved_external.marketplace_dir
                        if resolved_external is not None
                        else None
                    )
                    raise PromotedOverrideError(
                        f"Repository {repo_dir} pins marketplace {external}, which does "
                        f"not match resolved promoted marketplace {actual}"
                    )
                override = resolved_external
        token = _ACTIVE_SCOPE.set(
            _ScopeEntry(
                key=key,
                active=override is not None,
                override=override,
                machine_override=machine_override,
                leases=lease_stack,
                external_overrides=externals,
            )
        )
        try:
            yield override
        finally:
            _ACTIVE_SCOPE.reset(token)


@contextlib.contextmanager
def acquire_promoted_override() -> Iterator[PromotedMarketplaceOverride | None]:
    """Yield the enclosing scope's leased machine override, or lease one fresh."""
    entry = _ACTIVE_SCOPE.get()
    if entry is not None:
        yield entry.machine_override
        return
    with resolve_leased_promoted_marketplace_override() as override:
        yield override


def active_scoped_machine_override() -> tuple[bool, PromotedMarketplaceOverride | None]:
    """Return ``(in_scope, machine_override)`` when inside an active promoted scope."""
    entry = _ACTIVE_SCOPE.get()
    if entry is None:
        return False, None
    return True, entry.machine_override


def effective_repo_context() -> Path | None:
    """Resolve the invocation/project repository directory for marketplace selection."""
    from . import update_auth_context, update_cli

    try:
        mc = update_auth_context._marketplace_context
        if getattr(mc, "__module__", "") != update_auth_context.__name__:
            active_repo: object = mc()
        else:
            active_repo = (
                update_cli._invocation_update_context()
                or update_cli._project_update_context()
            )
        if isinstance(active_repo, Path) and active_repo.is_dir():
            return active_repo
    except (OSError, ValueError, RuntimeError):
        return None
    return None


def run_with_promoted_marketplace_scope(
    fn: Callable[[], int],
    *,
    home: Path,
    copilot_home: Path,
    repo_dir: Path | None = None,
) -> int:
    """Run ``fn`` under ``promoted_marketplace_scope``, failing closed cleanly on errors."""
    from . import output

    try:
        with promoted_marketplace_scope(
            home=home, copilot_home=copilot_home, repo_dir=repo_dir
        ):
            return fn()
    except PromotedOverrideError as error:
        output.err(f"Promoted-footprint override error: {error}")
        return 1


def scoped_promoted_marketplace(
    home_fn: Callable[[], Path],
    copilot_home_fn: Callable[[], Path],
    *,
    repo_dir_from_first_arg: bool = False,
) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    """Decorate a multi-plugin operation so it leases and validates the override once."""
    def decorator(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        @functools.wraps(fn)
        def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            repo_dir: Path | None = None
            if repo_dir_from_first_arg:
                candidate = args[0] if args else kwargs.get("repo_dir")
                if isinstance(candidate, Path):
                    repo_dir = candidate
            with promoted_marketplace_scope(
                home=home_fn(), copilot_home=copilot_home_fn(), repo_dir=repo_dir
            ):
                return fn(*args, **kwargs)

        return wrapper

    return decorator


def resolve_active_promoted_marketplace(
    *, home: Path, copilot_home: Path, repo_dir: Path | None = None
) -> PromotedMarketplaceOverride | None:
    """Return the validated promoted marketplace override for this context, or ``None``."""
    with promoted_marketplace_scope(
        home=home, copilot_home=copilot_home, repo_dir=repo_dir
    ) as override:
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
    if (
        existing is not None
        and existing.key.home == key.home
        and existing.key.copilot_home == key.copilot_home
        and existing.key.override_env == key.override_env
        and existing.key.disable_env == key.disable_env
    ):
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
    if active:
        return promoted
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
