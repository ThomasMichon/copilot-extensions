"""Stage a repo's OWN enabled plugins as per-launch ``--plugin-dir`` args.

For a headless bridge launch of a repo's agent, read the same repository settings
that declare its desired stack -- ``.github/copilot/settings.json``
(Copilot-native) or, as a fallback, ``.claude/settings.json`` (Claude
convention) -- resolve every enabled identity to a concrete payload directory,
and compose the complete launch explicitly through ``--plugin-dir``. Staging is
per-launch, scoped to that one process; this module **never** writes
``~/.copilot/settings.json`` (``enabledPlugins`` /
``extraKnownMarketplaces``), never registers a marketplace, and never enables a
plugin globally.

Why this exists (verified, dotfiles#905): Copilot ACP mode does not activate
repository ``enabledPlugins`` by itself. The bridge therefore treats those
settings as the desired-stack declaration and supplies every resolved payload
explicitly. Local marketplaces provide source directories; installed inventory
provides the fallback for remote marketplaces and other identities without a
resolvable local source.

Marketplace/plugin/settings resolution across the Copilot-native and Claude
conventions (native preferred) lives in the shared, vendored ``plugin_resolve``
lib; this module keeps only the bridge-specific complete-stack staging and
leak-safe policy.

Every function fails safe: any error yields an empty result, never an exception
into the dispatch path.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from plugin_resolve import (
    PROMOTED_MARKETPLACE_NAME,
    PROMOTED_OVERRIDE_ENV,
    PROMOTED_OVERRIDE_FILE_NAME,
    MarketplaceSourceKind,
    PromotedMarketplaceOverride,
    PromotedOverrideError,
    has_plugin_manifest,
    load_marketplace,
    local_marketplace_path,
    marketplace_manifest_name,
    marketplace_source_kind,
    plugin_dir,
    read_repo_settings,
    resolve_promoted_marketplace_override,
    resolve_repo_plugins,
    split_source,
)

log = logging.getLogger("agent-bridge")

_INSTALLED = Path("~/.copilot/installed-plugins").expanduser()


@dataclass(frozen=True)
class _PromotedOverrideState:
    configured: bool
    override: PromotedMarketplaceOverride | None
    configured_root: Path | None
    verified_plugins: dict[str, Path]


_BATCH_PROMOTED_OVERRIDE: ContextVar[_PromotedOverrideState | None] = ContextVar(
    "_BATCH_PROMOTED_OVERRIDE", default=None,
)


def _plugin_manifest_name(plugin_root: Path) -> str | None:
    """Return the declared ``name`` from a plugin's manifest, or ``None`` if invalid."""
    for rel in (
        Path("plugin.json"),
        Path(".github") / "plugin" / "plugin.json",
        Path(".claude-plugin") / "plugin.json",
    ):
        manifest = plugin_root / rel
        if not manifest.is_file():
            continue
        try:
            parsed = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(parsed, dict):
            return None
        declared = parsed.get("name")
        return declared.strip() if isinstance(declared, str) and declared.strip() else None
    return None


def _verified_promoted_plugins(override: PromotedMarketplaceOverride) -> dict[str, Path] | None:
    """Validate marketplace and per-plugin manifest identities once per snapshot."""
    mp = load_marketplace(override.marketplace_dir)
    if mp is None or mp.name != PROMOTED_MARKETPLACE_NAME:
        log.warning(
            "Promoted marketplace at %s does not declare marketplace name %r -- refusing",
            override.marketplace_dir, PROMOTED_MARKETPLACE_NAME,
        )
        return None
    verified: dict[str, Path] = {}
    for name, candidate in override.plugins.items():
        if not has_plugin_manifest(candidate):
            continue
        declared = _plugin_manifest_name(candidate)
        if declared != name:
            log.warning(
                "Refusing promoted plugin %r at %s: plugin.json declares name %r",
                name, candidate, declared,
            )
            continue
        verified[name] = candidate
    return verified


def _configured_footprint_root(env: Mapping[str, str] | None = None) -> Path | None:
    """Best-effort extraction of the configured footprint root even if validation failed."""
    environ = os.environ if env is None else env
    raw = environ.get(PROMOTED_OVERRIDE_ENV)
    if raw is None or raw == "":
        cfg_file = Path.home() / ".copilot-extensions" / PROMOTED_OVERRIDE_FILE_NAME
        try:
            info = cfg_file.lstat()
        except OSError:
            return None
        if (
            stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_size > 65536
        ):
            return None
        try:
            with cfg_file.open("rb") as stream:
                opened = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or (info.st_dev, info.st_ino) != (opened.st_dev, opened.st_ino)
                ):
                    return None
                raw_bytes = stream.read(65537)
            if len(raw_bytes) > 65536:
                return None
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, UnicodeError, ValueError):
            return None
        if not isinstance(parsed, dict) or not isinstance(parsed.get("path"), str):
            return None
        raw = parsed["path"]
    text = raw.strip()
    if not text:
        return None
    try:
        candidate = Path(text).expanduser()
        return candidate.resolve() if candidate.is_absolute() else None
    except OSError:
        return None


def _promoted_override(env: Mapping[str, str] | None = None) -> _PromotedOverrideState:
    """Resolve the machine-local promoted-footprint override snapshot.

    When an override is configured but invalid/unreadable, logs a warning and
    returns ``configured=True, override=None`` along with the best-effort
    ``configured_root`` so callers fail closed for ``copilot-extensions`` (both
    blocking ``installed-plugins`` fallback and rejecting stale generation paths
    inside the configured footprint) without disturbing unrelated marketplaces.
    """
    try:
        override = (
            resolve_promoted_marketplace_override()
            if env is None
            else resolve_promoted_marketplace_override(env=env)
        )
    except (PromotedOverrideError, OSError) as exc:
        log.warning(
            "Configured promoted-footprint marketplace override is invalid -- "
            "refusing fallback to installed-plugins for %s: %s",
            PROMOTED_MARKETPLACE_NAME, exc,
        )
        return _PromotedOverrideState(
            configured=True,
            override=None,
            configured_root=_configured_footprint_root(env),
            verified_plugins={},
        )
    if override is None:
        return _PromotedOverrideState(
            configured=False, override=None, configured_root=None, verified_plugins={},
        )
    verified = _verified_promoted_plugins(override)
    if verified is None:
        return _PromotedOverrideState(
            configured=True,
            override=None,
            configured_root=override.footprint_root,
            verified_plugins={},
        )
    return _PromotedOverrideState(
        configured=True,
        override=override,
        configured_root=override.footprint_root,
        verified_plugins=verified,
    )


def _is_within_footprint(candidate: Path, footprint_root: Path) -> bool:
    try:
        return candidate.resolve().is_relative_to(footprint_root.resolve())
    except OSError:
        return False


def _resolve_promoted_plugin(
    name: str,
    promoted: _PromotedOverrideState,
) -> Path | None:
    if promoted.override is None:
        return None
    return promoted.verified_plugins.get(name)


def apply_promoted_override_to_prepared(
    prepared: dict[str, str],
    *,
    prepared_context: dict[str, Any] | None = None,
    environment: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Apply active promoted-footprint selection to ``prepare_local_plugins()`` output.

    Upgrades stale generation paths inside the configured footprint (as well as
    ``installed-plugins`` or staged remote cache paths) for ``copilot-extensions``
    to the live active promoted generation, fails closed if active validation
    failed, and preserves external operator checkouts outside the footprint root.
    Zero I/O when no ``copilot-extensions`` plugin is present in ``prepared``.
    """
    if not any(split_source(src)[1] == PROMOTED_MARKETPLACE_NAME for src in prepared):
        return prepared
    promoted = _promoted_override(env=environment)
    if not promoted.configured:
        return prepared

    updated: dict[str, str] = {}
    for source, raw_dir in prepared.items():
        name, marketplace = split_source(source)
        if marketplace != PROMOTED_MARKETPLACE_NAME:
            updated[source] = raw_dir
            continue
        candidate = Path(raw_dir)
        in_footprint = (
            promoted.configured_root is not None
            and _is_within_footprint(candidate, promoted.configured_root)
        )
        in_installed = _is_within_footprint(candidate, _INSTALLED)
        in_venue_staging = "copilot-venue-plugins" in candidate.parts
        if not (in_footprint or in_installed or in_venue_staging):
            # External manual operator checkout outside the promoted footprint.
            updated[source] = raw_dir
            continue
        live_dir = _resolve_promoted_plugin(name, promoted)
        if live_dir is not None:
            updated[source] = str(live_dir)

    if prepared_context is not None:
        if isinstance(prepared_context.get("logical_payloads"), dict):
            prepared_context["logical_payloads"] = dict(updated)
        if isinstance(prepared_context.get("plugins"), list):
            prepared_context["plugins"] = [
                item for item in prepared_context["plugins"]
                if not isinstance(item, str) or item in updated
            ]
    return updated


def _installed_dir(name: str, marketplace: str) -> Path | None:
    """The installed plugin dir (``installed-plugins/<mp>/<name>``) if present."""
    if (
        not name
        or not marketplace
        or Path(name).name != name
        or Path(marketplace).name != marketplace
    ):
        return None
    d = _INSTALLED / marketplace / name
    try:
        d.resolve().relative_to(_INSTALLED.resolve())
    except ValueError:
        return None
    if has_plugin_manifest(d):
        return d
    return None


def repo_plugin_dir_args(anchor: str | Path | None) -> list[str]:
    """``--plugin-dir`` args for a repo's explicitly activated plugin stack.

    ``anchor`` is the repo checkout root. Its committed plugin config is resolved
    **Copilot-native-first with a Claude fallback** by ``plugin_resolve`` -- from
    ``.github/copilot/settings.json`` (+ ``settings.local.json``) and, as a
    fallback, ``.claude/settings.json`` (+ ``.claude/settings.local.json``), with
    each enabled ``name@marketplace`` resolved to its on-disk source dir in a local
    (``directory`` / ``local``) marketplace such as the ``.ai`` standard. A plugin
    from a local marketplace is staged from that source directory. An enabled
    plugin without a resolvable local source is staged from its installed
    payload when available. This is exhaustive because Copilot ACP launches
    ignore ``enabledPlugins`` and load plugin capabilities only from explicit
    ``--plugin-dir`` arguments. Leak-safe: never mutates global Copilot config;
    a plugin unavailable both locally and in the installed inventory is
    reported, not staged.

    Returns a flat ``["--plugin-dir", <dir>, ...]`` list. Fail-safe -> ``[]``.
    """
    try:
        if anchor is None:
            return []
        anchor = Path(anchor)
        settings = read_repo_settings(anchor)
        res = resolve_repo_plugins(anchor)
        uses_promoted_mp = any(
            split_source(source)[1] == PROMOTED_MARKETPLACE_NAME
            for source in (*res.resolved, *res.unresolved)
        )
        promoted = (
            _promoted_override()
            if uses_promoted_mp
            else _PromotedOverrideState(
                configured=False, override=None, configured_root=None, verified_plugins={},
            )
        )

        args: list[str] = []
        staged_local: list[str] = []
        staged_installed: list[str] = []
        unavailable: list[str] = []
        for source, resolved_dir in res.resolved.items():
            name, marketplace = split_source(source)
            if (
                marketplace == PROMOTED_MARKETPLACE_NAME
                and promoted.configured_root is not None
                and _is_within_footprint(resolved_dir, promoted.configured_root)
            ):
                # Refresh stale generation paths stamped inside the same footprint
                # to the live active generation (and fail closed if active validation
                # failed), while leaving manual operator checkouts outside
                # configured_root untouched.
                live_dir = _resolve_promoted_plugin(name, promoted)
                if live_dir is None:
                    unavailable.append(source)
                    continue
                args.extend(["--plugin-dir", str(live_dir)])
                staged_local.append(source)
                continue
            args.extend(["--plugin-dir", str(resolved_dir)])
            staged_local.append(source)

        installed_fallbacks: list[str] = []
        for source in res.unresolved:
            name, marketplace = split_source(source)
            if marketplace == PROMOTED_MARKETPLACE_NAME and promoted.configured:
                promoted_dir = _resolve_promoted_plugin(name, promoted)
                if promoted_dir is None:
                    unavailable.append(source)
                    continue
                args.extend(["--plugin-dir", str(promoted_dir)])
                staged_local.append(source)
                continue
            installed_dir = _installed_dir(name, marketplace)
            if installed_dir is None:
                unavailable.append(source)
                continue
            args.extend(["--plugin-dir", str(installed_dir)])
            staged_installed.append(source)
            if marketplace in settings.marketplaces:
                installed_fallbacks.append(source)

        staged = staged_local + staged_installed
        if staged:
            log.info(
                "Staged %d repo enabledPlugin(s) via --plugin-dir for %s "
                "(%d local source, %d installed payload; per-launch, not "
                "global-enabled): %s",
                len(staged), anchor, len(staged_local), len(staged_installed), staged,
            )
        if installed_fallbacks:
            log.info(
                "Used installed payload fallback for %d enabled plugin(s) "
                "without a resolvable local source: %s",
                len(installed_fallbacks), installed_fallbacks,
            )
        if unavailable:
            log.warning(
                "repo at %s enables %d plugin(s) not installed and not locally "
                "resolvable -- NOT staged and NOT global-enabled (install them at "
                "setup, or a remote-fetch backstop is needed): %s",
                anchor, len(unavailable), unavailable,
            )
        return args
    except Exception as exc:  # pragma: no cover - defensive
        log.debug("repo own-plugin staging failed for %s: %s", anchor, exc)
        return []


def _resolve_ref_dir(source: str, repo_roots: list[Path]) -> Path | None:
    """Resolve one ``PluginRef`` source to a local payload dir, or ``None``.

    Mirrors ``agent_codespaces.plugin_staging``'s local-marketplace lookup
    (first-wins across ``repo_roots``, shadowing-safe) without depending on
    that package -- both consume the same shared ``plugin_resolve``
    primitives. The **first** ``repo_roots`` entry whose settings declare
    ``marketplace`` at all *claims* it, regardless of source kind: a local
    declaration there resolves directly (success or failure stops here,
    never falling through to a different anchor's declaration of the same
    marketplace name); a non-local (remote) declaration there falls back to
    the installed-plugin payload instead, since there is no local source to
    read. Either way, a later anchor's own declaration of the same
    marketplace name is never consulted -- it would silently load a
    different or stale payload than the one the winning anchor actually
    declares. Only a marketplace **undeclared** by every ``repo_roots``
    entry falls back to the installed payload. Fail-safe -> ``None``.
    """
    name, marketplace = split_source(source)
    if not name or not marketplace:
        return None
    promoted: _PromotedOverrideState | None = None
    if marketplace == PROMOTED_MARKETPLACE_NAME:
        cached = _BATCH_PROMOTED_OVERRIDE.get()
        promoted = cached if cached is not None else _promoted_override()
    for root in repo_roots:
        try:
            settings = read_repo_settings(root)
        except Exception:  # pragma: no cover - defensive
            continue
        if marketplace not in settings.marketplaces:
            continue
        if marketplace_source_kind(marketplace, settings) is not MarketplaceSourceKind.LOCAL:
            # This anchor claims the marketplace name with a non-local
            # (remote) source -- there's nothing local to read here, but a
            # later anchor's own declaration of the same name must still
            # not be consulted.
            if promoted is not None and promoted.configured:
                return _resolve_promoted_plugin(name, promoted)
            return _installed_dir(name, marketplace)
        # This anchor claims the marketplace name -- resolve exactly here,
        # success or failure, and never consult another anchor or the
        # installed inventory for this source.
        mp_root = local_marketplace_path(marketplace, settings, repo_dir=root)
        if mp_root is None:
            return None
        mp_root = mp_root.resolve()
        if (
            promoted is not None
            and promoted.configured_root is not None
            and _is_within_footprint(mp_root, promoted.configured_root)
        ):
            return _resolve_promoted_plugin(name, promoted)
        mp = load_marketplace(mp_root)
        # Validate the declared manifest identity, which defaults to the
        # registration key unless this local source explicitly maps it.
        # A same-named plugin in a mismatched marketplace is never sufficient.
        payload = (
            plugin_dir(mp, name)
            if mp is not None and mp.name == marketplace_manifest_name(marketplace, settings)
            else None
        )
        if payload is None:
            return None
        payload = payload.resolve()
        try:
            payload.relative_to(mp_root)
        except ValueError:
            log.warning(
                "Refusing plugin %s outside marketplace root %s: %s",
                source, mp_root, payload,
            )
            return None
        return payload if has_plugin_manifest(payload) else None
    if promoted is not None and promoted.configured:
        return _resolve_promoted_plugin(name, promoted)
    return _installed_dir(name, marketplace)


def related_plugin_dir_args(
    repo: str | None, repo_roots: list[Path] | None = None,
) -> list[str]:
    """``--plugin-dir`` args for control-repo-declared related plugins.

    The **local-loopback** counterpart of a namespace-resolved (``codespace:``/
    ``container:``) target's ``extra_plugins`` staging: resolves every
    ``related_plugins_for_repo(repo)`` entry to a concrete payload dir on
    **this** machine (the dispatching machine, which a local-loopback target
    shares) rather than staging it anywhere -- there is nothing to copy, only
    to resolve. ``repo_roots`` defaults to every control-plane anchor
    (:func:`related_plugins.control_plane_anchors`). Fail-safe -> ``[]``; a
    source resolvable nowhere is skipped, never raised. A single reference
    that raises (e.g. a filesystem error) is likewise recorded as
    unresolved and does not abort resolution of the remaining references --
    one broken plugin must never discard an already-resolved stack.
    """
    try:
        from .related_plugins import control_plane_anchors, related_plugins_for_repo

        roots = (
            list(repo_roots) if repo_roots is not None else control_plane_anchors()
        )
        refs = related_plugins_for_repo(repo, anchors=roots)
        if not refs:
            return []
        batch_promoted = (
            _promoted_override()
            if any(split_source(ref.source)[1] == PROMOTED_MARKETPLACE_NAME for ref in refs)
            else None
        )
        token = _BATCH_PROMOTED_OVERRIDE.set(batch_promoted)
        args: list[str] = []
        resolved: list[str] = []
        unresolved: list[str] = []
        try:
            for ref in refs:
                try:
                    payload = _resolve_ref_dir(ref.source, roots)
                except Exception as exc:  # pragma: no cover - defensive
                    log.debug(
                        "related-repo plugin resolution raised for %s: %s",
                        ref.source, exc,
                    )
                    unresolved.append(ref.source)
                    continue
                if payload is None:
                    unresolved.append(ref.source)
                    continue
                args.extend(["--plugin-dir", str(payload)])
                resolved.append(ref.source)
        finally:
            _BATCH_PROMOTED_OVERRIDE.reset(token)
        if resolved:
            log.info(
                "Resolved %d related-repo plugin(s) for local-loopback repo=%s "
                "-> --plugin-dir: %s",
                len(resolved), repo, resolved,
            )
        if unresolved:
            log.warning(
                "related-repo plugin(s) for repo=%s not resolvable locally -- "
                "NOT staged: %s",
                repo, unresolved,
            )
        return args
    except Exception as exc:  # pragma: no cover - defensive
        log.debug("related-repo plugin resolution failed for repo=%s: %s", repo, exc)
        return []
