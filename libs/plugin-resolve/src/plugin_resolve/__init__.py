"""``plugin_resolve`` -- shared Copilot CLI + Claude plugin resolution.

Given a **repo directory** or a **marketplace directory**, resolve plugin config
across *both* the Copilot-native and Claude conventions (native preferred, Claude
fallback):

- :func:`read_repo_settings` -- a repo's ``enabledPlugins`` +
  ``extraKnownMarketplaces`` (``.github/copilot/settings.json`` /
  ``.claude/settings.json``, with ``.local`` overrides).
- :func:`load_marketplace` / :func:`plugin_dir` -- a marketplace's manifest
  (``.github/plugin`` / ``.claude-plugin`` / ...) and a plugin's on-disk source
  dir (relative source + ``metadata.pluginRoot``).
- :func:`resolve_repo_plugins` -- the high-level "which of this repo's enabled
  plugins resolve to a local source dir" answer used by plugin-rollup callers.

Pure-stdlib, fail-safe, vendorable (mirrors ``config_migrate`` /
``ssh_manager`` / ``zdd``).
"""

from __future__ import annotations

from .conventions import (
    MARKETPLACE_MANIFEST_RELS,
    PLUGIN_MANIFEST_RELS,
    SETTINGS_RELS,
    MarketplaceSourceKind,
    has_plugin_manifest,
)
from .marketplace import (
    Marketplace,
    MarketplacePlugin,
    load_marketplace,
    marketplace_manifest_path,
    plugin_dir,
)
from .promoted_lease import (
    DEFAULT_LEASE_TTL_SECONDS as PROMOTED_DEFAULT_LEASE_TTL_SECONDS,
    LEASE_FILE_NAME as PROMOTED_LEASE_FILE_NAME,
    LEASE_SCHEMA as PROMOTED_LEASE_SCHEMA,
    LEASE_VERSION as PROMOTED_LEASE_VERSION,
    MAX_LEASE_TTL_SECONDS as PROMOTED_MAX_LEASE_TTL_SECONDS,
    WORKTREE_FOOTPRINTS_DIR as PROMOTED_WORKTREE_FOOTPRINTS_DIR,
    PromotedFootprintLease,
    PromotedLeaseError,
    active_promoted_footprint_lease,
    default_staging_dir as default_promoted_staging_dir,
    lease_file_path as promoted_lease_file_path,
    lease_lock as promoted_lease_lock,
    read_promoted_footprint_lease,
    remove_promoted_footprint_lease,
    restore_promoted_footprint_lease,
    validate_lease_ttl as validate_promoted_lease_ttl,
    write_promoted_footprint_lease,
)
from .promoted_override import (
    MARKETPLACE_NAME as PROMOTED_MARKETPLACE_NAME,
    OVERRIDE_ENV as PROMOTED_OVERRIDE_ENV,
    OVERRIDE_FILE_NAME as PROMOTED_OVERRIDE_FILE_NAME,
    PromotedMarketplaceOverride,
    PromotedOverrideError,
    configured_promoted_footprint_root,
    is_host_promoted_overlay,
    resolve_leased_promoted_marketplace_override,
    resolve_promoted_marketplace_override,
)
from .resolve import ResolvedPlugins, resolve_repo_plugins
from .settings import (
    RepoPluginSettings,
    local_marketplace_path,
    marketplace_manifest_name,
    marketplace_source_kind,
    read_committed_repo_settings,
    read_repo_settings,
    split_source,
)

__all__ = [
    "MARKETPLACE_MANIFEST_RELS",
    "PLUGIN_MANIFEST_RELS",
    "PROMOTED_DEFAULT_LEASE_TTL_SECONDS",
    "PROMOTED_LEASE_FILE_NAME",
    "PROMOTED_LEASE_SCHEMA",
    "PROMOTED_LEASE_VERSION",
    "PROMOTED_MARKETPLACE_NAME",
    "PROMOTED_MAX_LEASE_TTL_SECONDS",
    "PROMOTED_OVERRIDE_ENV",
    "PROMOTED_OVERRIDE_FILE_NAME",
    "PROMOTED_WORKTREE_FOOTPRINTS_DIR",
    "SETTINGS_RELS",
    "Marketplace",
    "MarketplacePlugin",
    "MarketplaceSourceKind",
    "PromotedFootprintLease",
    "PromotedLeaseError",
    "PromotedMarketplaceOverride",
    "PromotedOverrideError",
    "RepoPluginSettings",
    "ResolvedPlugins",
    "active_promoted_footprint_lease",
    "configured_promoted_footprint_root",
    "default_promoted_staging_dir",
    "has_plugin_manifest",
    "is_host_promoted_overlay",
    "load_marketplace",
    "local_marketplace_path",
    "marketplace_manifest_name",
    "marketplace_manifest_path",
    "marketplace_source_kind",
    "plugin_dir",
    "promoted_lease_file_path",
    "promoted_lease_lock",
    "read_committed_repo_settings",
    "read_promoted_footprint_lease",
    "read_repo_settings",
    "remove_promoted_footprint_lease",
    "resolve_leased_promoted_marketplace_override",
    "resolve_promoted_marketplace_override",
    "resolve_repo_plugins",
    "restore_promoted_footprint_lease",
    "split_source",
    "validate_promoted_lease_ttl",
    "write_promoted_footprint_lease",
]
