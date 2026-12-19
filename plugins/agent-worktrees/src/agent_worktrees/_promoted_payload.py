"""Resolve core plugin payloads from an active promoted-footprint marketplace override."""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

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


@dataclass(frozen=True)
class _ScopeKey:
    home: str
    copilot_home: str
    repo_dir: str
    override_env: str
    disable_env: str
    context_env: str


@dataclass
class _ScopeEntry:
    key: _ScopeKey
    active: bool
    override: PromotedMarketplaceOverride | None
    suppressed: bool = False
    machine_override: PromotedMarketplaceOverride | None = None
    global_override: PromotedMarketplaceOverride | None = None
    leases: contextlib.ExitStack | None = None
    external_overrides: dict[str, PromotedMarketplaceOverride] = field(
        default_factory=dict
    )
    acquired_overrides: dict[str, PromotedMarketplaceOverride] = field(
        default_factory=dict
    )
    staged_sources: dict[tuple[str, str], tuple[Path, str]] = field(
        default_factory=dict
    )
    owns_staging: bool = False
    cell_active_cache: dict[str, bool] = field(default_factory=dict)


_ACTIVE_SCOPE: contextvars.ContextVar[_ScopeEntry | None] = contextvars.ContextVar(
    "agent_worktrees_promoted_marketplace_scope", default=None
)
_PROCESS_STAGING_DIRS: list[object] = []


def _allocate_staging_root(name: str, existing: _ScopeEntry) -> Path:
    import atexit
    import tempfile

    td = tempfile.TemporaryDirectory(prefix=f"ce-promoted-src-{name}-")
    if existing.owns_staging and existing.leases is not None:
        return Path(existing.leases.enter_context(td))
    _PROCESS_STAGING_DIRS.append(td)
    atexit.register(td.cleanup)
    return Path(td.name)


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
        context_env=os.environ.get("COPILOT_EXTENSIONS_CONTEXT", ""),
    )


def _same_env_and_homes(left: _ScopeKey, right: _ScopeKey) -> bool:
    return (
        left.home == right.home
        and left.copilot_home == right.copilot_home
        and left.override_env == right.override_env
        and left.disable_env == right.disable_env
        and left.context_env == right.context_env
    )


def _is_ledger_owned_overlay(
    repo_dir: Path, current_entry: object, *, suite_root: Path
) -> bool:
    """Return True when ``current_entry`` matches a ledger-owned stamp (not an operator edit)."""
    from . import knowledge_overlay as overlay
    from . import promoted_footprint_overlay as pfo

    try:
        entries = pfo._load_ledger_unlocked(pfo.ledger_path(suite_root))
        settings_path = repo_dir / pfo._SETTINGS_REL
        entry = entries.get(pfo._normalize_key(settings_path))
    except (OSError, ValueError, pfo.PromotedFootprintOverlayError):
        return False
    if not isinstance(entry, dict) or entry.get("marketplace") != PROMOTED_MARKETPLACE_NAME:
        return False
    return bool(overlay.same_json_value(current_entry, entry.get("value")))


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
    current_entry = repo_settings.marketplaces.get(PROMOTED_MARKETPLACE_NAME)
    if _is_ledger_owned_overlay(repo_dir, current_entry, suite_root=suite_root):
        return None
    from . import promoted_footprint_overlay as pfo

    if isinstance(current_entry, dict) and isinstance(current_entry.get("source"), dict):
        normalized_entry = {
            **current_entry,
            "source": {**current_entry["source"], "path": os.fspath(local_mp)},
        }
        if getattr(pfo, "_is_healable_footprint_marketplace_entry")(normalized_entry, active):
            return None
    return local_mp


_INTERRUPTED_PROMOTION_MARKER = ".local-promotion-in-progress.json"


def _external_promoted_root(marketplace_dir: Path) -> Path:
    """Map an external local marketplace path to its containing promoted footprint root."""
    for ancestor in (marketplace_dir, *marketplace_dir.parents):
        if os.path.lexists(ancestor / LOCAL_MANIFEST_NAME) or os.path.lexists(
            ancestor / _INTERRUPTED_PROMOTION_MARKER
        ):
            return ancestor
    return marketplace_dir


def _resolve_ordinary_directory_marketplace(
    marketplace_dir: Path, *, repo_dir: Path
) -> PromotedMarketplaceOverride:
    """Validate an ordinary operator-owned directory marketplace without promotion metadata."""
    resolved_market = marketplace_dir.resolve()
    if not marketplace_dir.is_dir():
        raise PromotedOverrideError(
            f"Repository {repo_dir} selects missing local marketplace directory: {marketplace_dir}"
        )
    manifest_file = next(
        (
            marketplace_dir / rel
            for rel in (
                Path(".github/plugin/marketplace.json"),
                Path(".claude-plugin/marketplace.json"),
            )
            if (marketplace_dir / rel).is_file()
        ),
        None,
    )
    if manifest_file is None:
        raise PromotedOverrideError(
            f"Repository {repo_dir} selects local marketplace without marketplace.json: {marketplace_dir}"
        )
    try:
        parsed = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise PromotedOverrideError(
            f"Repository {repo_dir} local marketplace manifest is unreadable ({manifest_file}): {exc}"
        ) from exc
    raw_plugins = parsed.get("plugins") if isinstance(parsed, dict) else None
    if not isinstance(raw_plugins, list) or not raw_plugins:
        raise PromotedOverrideError(
            f"Repository {repo_dir} local marketplace must declare a non-empty plugins list: {manifest_file}"
        )
    plugins: dict[str, Path] = {}
    for entry in raw_plugins:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        source = entry.get("source")
        if not isinstance(name, str) or not name or not isinstance(source, str) or not source:
            continue
        pdir = (resolved_market / source).resolve()
        if pdir.is_relative_to(resolved_market) and (pdir / "plugin.json").is_file():
            plugins[name] = pdir
    if not plugins:
        raise PromotedOverrideError(
            f"Repository {repo_dir} local marketplace has no valid plugin entries: {manifest_file}"
        )
    return PromotedMarketplaceOverride(
        footprint_root=resolved_market,
        generation_root=resolved_market,
        marketplace_dir=resolved_market,
        source_commit="",
        generation_dir=None,
        plugins=plugins,
    )


def _lease_repo_override(
    repo_dir: Path,
    *,
    machine_override: PromotedMarketplaceOverride,
    suite_root: Path,
    lease_stack: contextlib.ExitStack,
    externals: dict[str, PromotedMarketplaceOverride],
) -> PromotedMarketplaceOverride:
    """Resolve and lease ``repo_dir``'s external promoted footprint, or return ``machine_override``."""
    external = _external_repo_marketplace(repo_dir, machine_override, suite_root=suite_root)
    if external is None:
        return machine_override
    machine_root = machine_override.footprint_root
    candidate_root = _external_promoted_root(external)
    ext_key = _lexical_path(external)
    cached = externals.get(ext_key)
    if cached is not None:
        return cached
    root_key = _lexical_path(candidate_root)
    if _same_path(candidate_root, machine_root):
        resolved_external: PromotedMarketplaceOverride | None = machine_override
    elif not (
        os.path.lexists(candidate_root / LOCAL_MANIFEST_NAME)
        or os.path.lexists(candidate_root / _INTERRUPTED_PROMOTION_MARKER)
    ):
        resolved_external = _resolve_ordinary_directory_marketplace(external, repo_dir=repo_dir)
    else:
        resolved_external = externals.get(root_key)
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
                externals[root_key] = resolved_external
    if resolved_external is not None and not _same_path(
        resolved_external.marketplace_dir, external
    ):
        gen_root = external.parent
        gens_dir = resolved_external.footprint_root / "generations"
        if (
            external.name == "marketplace"
            and _same_path(gen_root.parent, gens_dir)
            and external.is_dir()
        ):
            from plugin_resolve.promoted_override import _validate_marketplace_dir

            pinned_plugins = _validate_marketplace_dir(external, content_root=gen_root)
            resolved_external = PromotedMarketplaceOverride(
                footprint_root=resolved_external.footprint_root,
                generation_root=gen_root.resolve(),
                marketplace_dir=external.resolve(),
                source_commit=resolved_external.source_commit,
                generation_dir=gen_root.resolve()
                .relative_to(resolved_external.footprint_root.resolve())
                .as_posix(),
                plugins=pinned_plugins,
            )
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
    externals[ext_key] = resolved_external
    return resolved_external


@contextlib.contextmanager
def promoted_marketplace_scope(
    *,
    home: Path,
    copilot_home: Path,
    repo_dir: Path | None = None,
    inherit_repo: bool = False,
    owns_staging: bool = False,
) -> Iterator[PromotedMarketplaceOverride | None]:
    """Hold the shared promoted-footprint read lease and reuse one validated mapping.

    Reuses an already-active enclosing scope for the same ``(home, copilot_home,
    repo_dir, env)`` key. When ``repo_dir`` is omitted: ``inherit_repo=True``
    inherits the enclosing scope's repository override, whereas ``inherit_repo=False``
    selects the enclosing scope's global-target override (defaulting to the machine
    override, or the fallback checkout's override recorded during acquisition).
    Suppresses host overrides when ``COPILOT_EXTENSIONS_CONTEXT`` is set or when
    ``copilot_home`` is isolated without an explicit override env var.
    """
    key = _current_scope_key(home=home, copilot_home=copilot_home, repo_dir=repo_dir)
    existing = _ACTIVE_SCOPE.get()
    if existing is not None:
        if repo_dir is None and _same_env_and_homes(existing.key, key):
            yield existing.override if inherit_repo else existing.global_override
            return
        if existing.key == key:
            yield existing.override
            return

    if key.context_env or (
        not key.override_env and not _same_path(copilot_home, home / ".copilot")
    ):
        token = _ACTIVE_SCOPE.set(
            _ScopeEntry(key=key, active=False, override=None, suppressed=True)
        )
        try:
            yield None
        finally:
            _ACTIVE_SCOPE.reset(token)
        return

    suite_root = home / ".copilot-extensions"
    same_parent = (
        existing is not None
        and existing.leases is not None
        and _same_env_and_homes(existing.key, key)
    )
    parent_leases = existing.leases if same_parent and existing is not None else None
    parent_externals = (
        existing.external_overrides if same_parent and existing is not None else None
    )
    parent_acquired = (
        existing.acquired_overrides if same_parent and existing is not None else None
    )
    parent_staged = (
        existing.staged_sources if same_parent and existing is not None else None
    )
    parent_cell_cache = (
        existing.cell_active_cache if same_parent and existing is not None else None
    )
    with contextlib.ExitStack() as local_stack:
        lease_stack = parent_leases if parent_leases is not None else local_stack
        externals = parent_externals if parent_externals is not None else {}
        acquired_map = parent_acquired if parent_acquired is not None else {}
        staged_map = parent_staged if parent_staged is not None else {}
        if same_parent and existing is not None:
            machine_override = existing.machine_override
            global_override = existing.global_override
        else:
            machine_override = lease_stack.enter_context(
                resolve_leased_promoted_marketplace_override(root=suite_root)
            )
            global_override = machine_override
        override = machine_override
        if override is not None and repo_dir is not None:
            repo_key = _lexical_path(repo_dir)
            recorded = acquired_map.get(repo_key)
            if recorded is not None:
                override = recorded
            else:
                override = _lease_repo_override(
                    repo_dir,
                    machine_override=override,
                    suite_root=suite_root,
                    lease_stack=lease_stack,
                    externals=externals,
                )
                acquired_map[repo_key] = override
        token = _ACTIVE_SCOPE.set(
            _ScopeEntry(
                key=key,
                active=override is not None,
                override=override,
                suppressed=False,
                machine_override=machine_override,
                global_override=global_override,
                leases=lease_stack,
                external_overrides=externals,
                acquired_overrides=acquired_map,
                staged_sources=staged_map,
                owns_staging=(
                    existing.owns_staging
                    if same_parent and existing is not None
                    else owns_staging
                ),
                cell_active_cache=(
                    parent_cell_cache if parent_cell_cache is not None else {}
                ),
            )
        )
        try:
            yield override
        finally:
            _ACTIVE_SCOPE.reset(token)


@contextlib.contextmanager
def acquire_promoted_override() -> Iterator[tuple[bool, PromotedMarketplaceOverride | None]]:
    """Yield ``(suppressed, machine_override)`` from an enclosing scope or a fresh lease."""
    entry = _ACTIVE_SCOPE.get()
    if entry is not None:
        yield entry.suppressed, entry.machine_override
        return
    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
        yield True, None
        return
    from . import reconcile

    suite_root = reconcile._home() / ".copilot-extensions"
    with resolve_leased_promoted_marketplace_override(root=suite_root) as override:
        yield False, override


def lease_acquisition_targets(
    stack: contextlib.ExitStack,
    contexts: list[Path | None],
    *,
    machine_override: PromotedMarketplaceOverride,
    fallback: Path | None,
) -> dict[str, PromotedMarketplaceOverride]:
    """Acquire and retain promoted-footprint read leases for every target checkout before acquisition."""
    from . import reconcile

    entry = _ACTIVE_SCOPE.get()
    suite_root = reconcile._home() / ".copilot-extensions"
    lease_stack = (
        entry.leases if entry is not None and entry.leases is not None else stack
    )
    externals = (
        entry.external_overrides if entry is not None and entry.leases is not None else {}
    )
    target_overrides: dict[str, PromotedMarketplaceOverride] = {}
    candidates: list[Path] = [c for c in contexts if c is not None and c.is_dir()]
    if (
        any(c is None or not c.is_dir() for c in contexts)
        and fallback is not None
        and fallback.is_dir()
    ):
        candidates.append(fallback)
    for target in dict.fromkeys(candidates):
        target_key = _lexical_path(target)
        prior = (
            entry.acquired_overrides.get(target_key)
            if entry is not None and entry.leases is not None
            else None
        )
        resolved = (
            prior
            if prior is not None
            else _lease_repo_override(
                target,
                machine_override=machine_override,
                suite_root=suite_root,
                lease_stack=lease_stack,
                externals=externals,
            )
        )
        target_overrides[target_key] = resolved
    return target_overrides


def _write_isolated_marketplace(
    iso_path: Path, target_override: PromotedMarketplaceOverride
) -> Path:
    settings_file = iso_path / ".github" / "copilot" / "settings.local.json"
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(
        json.dumps(
            {
                "extraKnownMarketplaces": {
                    PROMOTED_MARKETPLACE_NAME: target_override.marketplace_definition()
                }
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    return iso_path


def materialize_leased_context(
    raw_ctx: Path | None,
    *,
    machine_override: PromotedMarketplaceOverride,
    fallback: Path | None,
    target_overrides: dict[str, PromotedMarketplaceOverride],
    iso_by_root: dict[str, Path],
    stack: contextlib.ExitStack,
    materialize_fn: Callable[..., Path | None],
) -> Path | None:
    """Materialize one acquisition context using its leased override without overwriting external pins."""
    import tempfile

    effective_target = (
        raw_ctx
        if (raw_ctx is not None and raw_ctx.is_dir())
        else (fallback if (fallback is not None and fallback.is_dir()) else None)
    )
    target_override = (
        target_overrides.get(_lexical_path(effective_target), machine_override)
        if effective_target is not None
        else machine_override
    )
    iso_key = _lexical_path(target_override.marketplace_dir)
    iso_path = iso_by_root.get(iso_key)
    if iso_path is None:
        iso_path = Path(
            stack.enter_context(tempfile.TemporaryDirectory(prefix="ce-promoted-acq-"))
        )
        iso_by_root[iso_key] = iso_path
    if target_override is not machine_override and effective_target is not None:
        try:
            repo_settings = read_repo_settings(effective_target)
            local_mp = local_marketplace_path(
                PROMOTED_MARKETPLACE_NAME, repo_settings, repo_dir=effective_target
            )
            if local_mp is not None and _same_path(local_mp, target_override.marketplace_dir):
                return effective_target
        except (OSError, ValueError):
            pass
        return _write_isolated_marketplace(iso_path, target_override)
    result = materialize_fn(
        raw_ctx, override=target_override, fallback=fallback, isolated_dir=iso_path,
    )
    if result is not None and effective_target is not None and _same_path(result, effective_target):
        try:
            post_mp = local_marketplace_path(
                PROMOTED_MARKETPLACE_NAME, read_repo_settings(result), repo_dir=result
            )
        except (OSError, ValueError):
            post_mp = None
        if post_mp is None or not _same_path(post_mp, target_override.marketplace_dir):
            return _write_isolated_marketplace(iso_path, target_override)
    return result


def record_acquisition_overrides(
    mapping: dict[Path | None, Path | None],
    *,
    fallback: Path | None = None,
    target_overrides: dict[str, PromotedMarketplaceOverride],
) -> None:
    """Propagate every target context's acquired override to subsequent planning."""
    entry = _ACTIVE_SCOPE.get()
    if entry is None:
        return
    for raw_ctx, effective_ctx in mapping.items():
        matched: PromotedMarketplaceOverride | None = None
        candidates: tuple[Path | None, ...] = (
            (effective_ctx, fallback)
            if raw_ctx is None or not raw_ctx.is_dir()
            else (effective_ctx, raw_ctx)
        )
        for candidate in candidates:
            if candidate is not None:
                matched = target_overrides.get(_lexical_path(candidate))
                if matched is not None:
                    break
        selected = matched if matched is not None else entry.machine_override
        if raw_ctx is None:
            entry.global_override = selected
        elif selected is not None:
            entry.acquired_overrides[_lexical_path(raw_ctx)] = selected


def scoped_promoted_plugin_dir(
    name: str, *, home: Path, copilot_home: Path
) -> tuple[bool, Path | None]:
    """Return ``(override_active, plugin_dir)`` from an already-held promoted scope.

    Never opens or closes a transient read lease: returns ``(False, None)`` when no
    matching enclosing ``promoted_marketplace_scope`` is active.
    """
    key = _current_scope_key(home=home, copilot_home=copilot_home)
    existing = _ACTIVE_SCOPE.get()
    if (
        existing is None
        or not _same_env_and_homes(existing.key, key)
        or not existing.active
        or existing.override is None
    ):
        return False, None
    return True, existing.override.plugin_dir(name)


def namespaced_cell_active(name: str) -> bool:
    """Return True when ``name`` uses a namespaced installation cell (skip promoted override)."""
    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
        return True
    entry = _ACTIVE_SCOPE.get()
    if entry is not None and name in entry.cell_active_cache:
        return entry.cell_active_cache[name]
    from . import reconcile
    from .reconcile_application_footprint import is_application_footprint_managed

    result = False
    if not is_application_footprint_managed(name, reconcile._home()):
        installed = reconcile.core_installed_payload_dir(name)
        if (
            installed is not None
            and reconcile.installation_cell_eligibility(name, installed) is True
        ):
            try:
                resolution = reconcile.resolve_runtime_installation(name, installed)
            except (OSError, ValueError):
                result = True
            else:
                result = resolution.context is not None
    if entry is not None:
        entry.cell_active_cache[name] = result
    return result


def _matching_leased_override(
    name: str, payload: Path
) -> PromotedMarketplaceOverride | None:
    """Return the active scope's leased override owning ``(name, payload)``, if any."""
    existing = _ACTIVE_SCOPE.get()
    if existing is None or existing.suppressed:
        return None
    candidates: list[PromotedMarketplaceOverride] = []
    if existing.override is not None:
        candidates.append(existing.override)
    if existing.machine_override is not None:
        candidates.append(existing.machine_override)
    if existing.global_override is not None:
        candidates.append(existing.global_override)
    candidates.extend(existing.acquired_overrides.values())
    candidates.extend(existing.external_overrides.values())
    for candidate in candidates:
        pdir = candidate.plugin_dir(name)
        if pdir is not None:
            try:
                if _same_path(pdir, payload):
                    return candidate
            except OSError:
                continue
    return None


def active_promoted_commit(name: str, payload: Path) -> str:
    """Return the leased promoted override's ``source_commit`` when source-qualified staging applies."""
    matched = _matching_leased_override(name, payload)
    if (
        matched is None
        or len(matched.source_commit) != 40
        or not _read_promoted_source_tree(matched)
    ):
        return ""
    return matched.source_commit


def incumbent_legacy_owner(
    name: str, payload: Path, runtime_root: Path
) -> Path | None:
    """Return the recorded command owner (or incumbent installed-plugins) for promoted legacy installs."""
    if _matching_leased_override(name, payload) is None:
        return None
    if not (payload / "scripts" / "command_binding.py").is_file():
        return None
    manifest_path = runtime_root / "deploy-manifest.json"
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, ValueError):
            data = None
        if isinstance(data, dict):
            binding = data.get("commandBinding")
            cb_root = binding.get("payloadRoot") if isinstance(binding, dict) else None
            if isinstance(cb_root, str) and cb_root:
                recorded = Path(cb_root)
                try:
                    if _same_path(recorded, payload):
                        return None
                except OSError:
                    pass
                return recorded if recorded.is_dir() else None
    from . import reconcile

    incumbent = reconcile.core_installed_payload_dir(name)
    if incumbent is None:
        return None
    try:
        if _same_path(incumbent, payload):
            return None
    except OSError:
        return None
    return incumbent


def _raise_walk_error(error: OSError) -> None:
    raise error


def _is_ordinary_entry(path: Path) -> bool:
    import stat

    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        return False
    return not bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _copy_ordinary_tree(source: Path, destination: Path) -> None:
    import shutil

    if not _is_ordinary_entry(source) or not source.is_dir():
        raise PromotedOverrideError(f"Promoted payload is not an ordinary directory: {source}")
    destination.mkdir(parents=True, exist_ok=False)
    for root_str, dirnames, filenames in os.walk(
        source, followlinks=False, onerror=_raise_walk_error
    ):
        rel = Path(root_str).relative_to(source)
        target_dir = destination / rel
        for dirname in dirnames:
            src_dir = Path(root_str) / dirname
            if not _is_ordinary_entry(src_dir):
                raise PromotedOverrideError(f"Promoted payload contains symlinked directory: {src_dir}")
            (target_dir / dirname).mkdir(parents=True, exist_ok=True)
        for filename in filenames:
            src_file = Path(root_str) / filename
            if not _is_ordinary_entry(src_file) or not src_file.is_file():
                raise PromotedOverrideError(f"Promoted payload contains non-ordinary file: {src_file}")
            shutil.copy2(src_file, target_dir / filename)


def _read_promoted_source_tree(override: PromotedMarketplaceOverride) -> str:
    manifest_path = override.footprint_root / LOCAL_MANIFEST_NAME
    if not manifest_path.is_file():
        return ""
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return ""
    tree = data.get("source_tree") if isinstance(data, dict) else None
    return tree if isinstance(tree, str) and len(tree) == 40 else ""


def stage_promoted_source_payload(
    name: str, payload: Path
) -> tuple[Path, str] | None:
    """Stage a source-qualified copy of a promoted payload with lifetime bound to execution."""
    import subprocess
    import sys

    existing = _ACTIVE_SCOPE.get()
    if existing is None or existing.suppressed or existing.leases is None:
        return None
    override = _matching_leased_override(name, payload)
    if override is None or len(override.source_commit) != 40:
        return None
    vrs_path = payload / "scripts" / "versioned_runtime_source.py"
    if not vrs_path.is_file() or not (payload / "pyproject.toml").is_file():
        return None
    source_tree = _read_promoted_source_tree(override)
    if not source_tree:
        return None
    cache_key = (name, _lexical_path(payload))
    cached = existing.staged_sources.get(cache_key)
    if cached is not None and cached[0].is_dir():
        return cached
    staging_root = _allocate_staging_root(name, existing)
    staged = staging_root / name
    _copy_ordinary_tree(payload, staged)
    helper = """
import json, sys
from pathlib import Path
scripts_dir, staged_dir, plugin, commit, tree = sys.argv[1:]
sys.path.insert(0, scripts_dir)
import versioned_runtime_source as vrs
staged = Path(staged_dir)
sf = staged / vrs.SOURCE_FILE
if sf.exists() or sf.is_symlink():
    sf.unlink()
pkg_ver = vrs.payload_package_version(staged, plugin)
digest = vrs.assembly_hash(staged)
rt_ver = vrs.runtime_version(pkg_ver, commit, digest)
ident = vrs.SourceIdentity(plugin, pkg_ver, commit, tree, digest, rt_ver)
sf.write_text(json.dumps(ident.document(), indent=2, sort_keys=True) + "\\n", encoding="utf-8", newline="\\n")
obs = vrs.read_source_identity(staged, pkg_ver, plugin=plugin)
if obs is None or obs.document() != ident.document():
    raise ValueError("staged promoted payload failed source-identity validation")
print(json.dumps({"runtime_source": obs.document(), "runtime_version": obs.runtime_version}, sort_keys=True))
"""
    from agent_procutil import no_window_kwargs

    res = subprocess.run(
        [sys.executable, "-I", "-B", "-c", helper, str(staged / "scripts"), str(staged),
         name, override.source_commit, source_tree],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        check=False, **no_window_kwargs(),
    )
    if res.returncode != 0 or not res.stdout.strip():
        raise PromotedOverrideError(
            f"Failed to stage source-qualified promoted payload for {name}: {res.stderr.strip()}"
        )
    result_pair = (staged, res.stdout.strip())
    existing.staged_sources[cache_key] = result_pair
    return result_pair


def local_checkout_marketplace_lookup(
    name: str, repo_dir: Path | None = None
) -> tuple[bool, Path | None]:
    """Return ``(claimed, plugin_dir)`` from the checkout's local directory marketplace."""
    context = repo_dir if repo_dir is not None else effective_repo_context()
    if context is None:
        return False, None
    try:
        from plugin_resolve import (
            load_marketplace,
            marketplace_manifest_name,
            plugin_dir as resolve_plugin_dir,
        )

        settings = read_repo_settings(context)
        local_mp = local_marketplace_path(PROMOTED_MARKETPLACE_NAME, settings, repo_dir=context)
        if local_mp is None:
            return False, None
        marketplace = load_marketplace(local_mp)
        if marketplace is None or marketplace.name != marketplace_manifest_name(PROMOTED_MARKETPLACE_NAME, settings):
            return False, None
        return True, resolve_plugin_dir(marketplace, name)
    except (ImportError, OSError, ValueError):
        return False, None


def local_checkout_plugin_dir(name: str, repo_dir: Path | None = None) -> Path | None:
    """Resolve ``name`` from the checkout's configured local directory marketplace catalog."""
    return local_checkout_marketplace_lookup(name, repo_dir)[1]


def resolve_scoped_payload_dir(
    name: str,
    context: Path | None,
    active_override: PromotedMarketplaceOverride | None,
    *,
    fallback: Path | None = None,
    use_effective_context: bool = False,
) -> Path | None:
    """Resolve payload inside an active scope: override > local checkout > fallback/installed."""
    from . import reconcile

    if active_override is not None and not namespaced_cell_active(name):
        return active_override.plugin_dir(name)
    if (
        (context is not None or use_effective_context)
        and not namespaced_cell_active(name)
        and not os.environ.get("COPILOT_EXTENSIONS_CONTEXT")
    ):
        claimed, local_pdir = local_checkout_marketplace_lookup(name, context)
        if claimed:
            return local_pdir
    return fallback if fallback is not None else reconcile.core_installed_payload_dir(name)


def effective_core_payload_dir(name: str, *, repo_dir: Path | None = None) -> Path | None:
    """Resolve core plugin payload from active promoted scope, local checkout, or installed-plugins."""
    from . import reconcile

    home, copilot_home = reconcile._home(), reconcile._copilot_home()
    with promoted_marketplace_scope(home=home, copilot_home=copilot_home, repo_dir=repo_dir) as active_override:
        resolved = resolve_scoped_payload_dir(
            name, repo_dir, active_override,
            use_effective_context=_same_path(copilot_home, home / ".copilot"),
        )
        if resolved is not None or active_override is not None or namespaced_cell_active(name) or os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
            return resolved
        return local_checkout_plugin_dir(name, repo_dir)


def find_installed_worktrees_plugin_dir(
    *, home: Path, copilot_home: Path, marketplace: str
) -> Path | None:
    """Locate the agent-worktrees plugin (active promoted scope, Copilot CLI install tree, or local checkout)."""
    active, promoted = scoped_promoted_plugin_dir(
        "agent-worktrees", home=home, copilot_home=copilot_home,
    )
    if active and not namespaced_cell_active("agent-worktrees"):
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
    return local_checkout_plugin_dir("agent-worktrees")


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
            home=home, copilot_home=copilot_home, repo_dir=repo_dir, owns_staging=True
        ):
            return fn()
    except PromotedOverrideError as error:
        output.err(f"Promoted-footprint override error: {error}")
        return 1
