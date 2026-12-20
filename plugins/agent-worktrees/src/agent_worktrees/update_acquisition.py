"""Bounded payload acquisition recovery, never an installer retry scheduler."""

from __future__ import annotations

import dataclasses
import inspect
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, TypedDict, TypeVar, cast

from . import output, update_events, update_auth_context as _auth
from . import update_payload_proof as _proof
from .update_payload_proof import (  # re-exported proof seams patched by tests
    _bounded_origin_url as _bounded_origin_url,
    _checkout_matches_commit as _checkout_matches_commit,
    _ledger_names as _ledger_names,
    _matches_remote_origin as _matches_remote_origin,
    _payload_trees_match as _payload_trees_match,
    _unlinked_inventory_paths as _unlinked_inventory_paths,
)
from .update_payload_proof import _StatFingerprint, _checkout_fingerprints, _snapshot_source_tree

_T = TypeVar("_T")

if TYPE_CHECKING:
    from .activation_preservation import ActivationCustody


_REFUSAL = re.compile(
    r"\b(?:401|403|EACCES|EPERM|EINTEGRITY|unauthori[sz]ed|authentication|"
    r"policy|checksum|signature|certificate|hash)\b|permission denied|access is denied|"
    r"\b(?:CERT|ERR_TLS|ERR_SSL)_",
    re.IGNORECASE,
)
_TRANSIENT = re.compile(
    r"\b(?:ECONNRESET|ECONNREFUSED|EAI_AGAIN|ETIMEDOUT)\b|"
    r"\bHTTP(?:/\d(?:\.\d)?)?\s+(?:502|503|504)\b",
    re.IGNORECASE,
)
# Copilot CLI fingerprints, copies and hashes the whole payload tree before it
# writes; large payloads on Windows can stay read-only well past two minutes.
_TOTAL_BUDGET_S = 1200.0
_ATTEMPT_TIMEOUT_S = 600.0
_PROOF_BUDGET_S = 60.0  # an optional skip proof; over budget, acquisition runs
_BACKOFF_S = 1.0
_WINDOWS = os.name == "nt"
_POSIX_CLEANUP_S = 2.0


class _Environment(TypedDict, total=False):
    env: Mapping[str, str]


class _Settlement(TypedDict, total=False):
    on_settled: Callable[[], None]


class _NativeDeadline(TypedDict, total=False):
    native_write_deadline: float


class _QuiescentPayloadTimeout(subprocess.TimeoutExpired):
    """A payload update timed out after its Windows Job was confirmed empty."""


def _run_update(
    argv: list[str], *, cwd: Path | None, timeout: float,
    env: Mapping[str, str] | None = None,
    on_settled: Callable[[], None] | None = None,
    native_write_deadline: float | None = None,
) -> subprocess.CompletedProcess[str]:
    if not _WINDOWS:
        from agent_procutil.owned_process import OwnedCleanupError, _PreparationTimeout, run_owned
        from agent_procutil.owned_budget import OwnedExecutionBudget
        from .installer_run import InstallerCleanupError, InstallerLaunchError

        try:
            return run_owned(
                argv, cwd=cwd, timeout=timeout,
                env=dict(env) if env is not None else None,
                on_settled=on_settled or (lambda: None),
                budget=OwnedExecutionBudget.from_timeout(
                    timeout + _POSIX_CLEANUP_S, cleanup_reserve=_POSIX_CLEANUP_S,
                ),
            )
        except _PreparationTimeout as error:
            raise InstallerLaunchError("payload budget expired before launch") from error
        except OwnedCleanupError as error:
            raise InstallerCleanupError(
                "owned POSIX payload cleanup unverified",
                process=error.process, job=error.job,
            ) from error
    from . import installer_run

    lines: list[str] = []
    native_options: _NativeDeadline = (
        {"native_write_deadline": native_write_deadline}
        if native_write_deadline is not None else {}
    )
    result = installer_run.run_installer(
        argv, cwd=cwd, env=os.environ if env is None else env, deadline_s=timeout,
        log=lines.append, require_tree_exit=True,
        **native_options,
    )
    text = "\n".join(lines)
    if result.rc is None and result.status.startswith("timed out"):
        raise _QuiescentPayloadTimeout(argv, timeout, output=text)
    return subprocess.CompletedProcess(
        argv, result.rc if result.rc is not None else 1, text,
        result.status if result.rc is None else "",
    )


def _run_install(
    argv: list[str], identity: str, *, cwd: Path | None, timeout: float,
    env: Mapping[str, str] | None = None, custody: ActivationCustody | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    auth_context: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Preserve activation using the caller's bounded executor.

    Windows runners retain witnessed Job exit. POSIX runners notify settlement
    only after native group confirmation, root reap and output-worker settlement.
    """
    from . import activation_preservation, installer_run

    environment: _Environment = {"env": env} if env is not None else {}
    started = monotonic()
    if not _WINDOWS:
        from agent_procutil.owned_process import require_caller_owned_support

        try:
            require_caller_owned_support()
        except (OSError, RuntimeError) as error:
            raise installer_run.InstallerLaunchError(f"payload caller preflight failed: {error}") from error
    guard = (
        custody.preserve(identity) if custody is not None
        else activation_preservation.preserve_activation_durably(identity)
    )
    with guard as preservation:
        remaining = timeout - (monotonic() - started)
        if remaining <= 0:
            preservation.confirm_not_launched()
            raise installer_run.InstallerLaunchError(
                "payload command budget exhausted during activation recovery; no child launched"
            )
        try:
            settlement: _Settlement = (
                {"on_settled": preservation.confirm_posix_quiescent} if not _WINDOWS else {}
            )
            result = _auth.run_acquisition(
                runner or _run_update, argv,
                context=auth_context if auth_context is not None else cwd,
                marketplace=identity.rpartition("@")[2],
                cwd=cwd, timeout=remaining, **environment, **settlement,
            )
        except _QuiescentPayloadTimeout:
            if _WINDOWS:
                preservation.confirm_quiescent()
            raise
        except installer_run.InstallerLaunchError:
            preservation.confirm_not_launched()
            raise
        except OSError as error:
            from agent_procutil import SyncProcessLaunchError

            if _WINDOWS or isinstance(error, SyncProcessLaunchError):
                preservation.confirm_not_launched()
            raise
        if _WINDOWS:
            preservation.confirm_quiescent()
        return cast("subprocess.CompletedProcess[str]", result)


def _refusal_reason(detail: str) -> str | None:
    refusal = _REFUSAL.search(detail)
    return refusal.group(0) if refusal else _numeric_refusal(detail)


def _numeric_refusal(detail: str) -> str | None:
    low = detail.lower()
    if update_events._marker(low, update_events._ERRNO, 5) or update_events._os_error(
        low, posix=(5,),
    ):
        return "I/O error"
    if (
        update_events._marker(low, update_events._WINERROR, 5)
        or any(update_events._marker(low, update_events._ERRNO, code) for code in (1, 13))
        or update_events._os_error(low, windows=(5,), posix=(1, 13))
    ):
        return "permission denied"
    return None


def _contention_marker(detail: str) -> str | None:
    low = detail.lower()
    for code in (33, 32):
        if (
            update_events._marker(low, update_events._WINERROR, code)
            or update_events._os_error(low, windows=(code,))
        ):
            return f"WinError {code}"
    return None


_SOURCE_DIGEST = re.compile(r"[0-9a-f]{64}")
_MAX_JSON_BYTES = 4 * 1024 * 1024


@dataclasses.dataclass(frozen=True)
class _CatalogPlugin:
    version: str
    source_dir: Path
    rel_path: str
    file_fingerprints: Mapping[str, _StatFingerprint | None] | None = None


@dataclasses.dataclass(frozen=True)
class RefreshedCatalog:
    """A registered network catalog read right after its refresh, with each plugin's proven source."""

    marketplace: str
    home: Path
    cache: Path
    catalog_root: Path
    manifest_rel: str
    origin: str
    raw_origin: str
    head: str
    plugins: Mapping[str, _CatalogPlugin]
    checkout_fingerprints: tuple[_StatFingerprint | None, ...] = ()

    @property
    def generation(self) -> tuple[Any, ...]:
        """The cache and source identity this proof saw, independent of which targets it proves."""
        return (
            self.marketplace, self.home, self.cache, self.catalog_root, self.manifest_rel, self.origin,
            self.raw_origin, self.head, self.checkout_fingerprints,
        )


def _json(root: Path, path: Path, *, jsonc: bool) -> dict[str, Any]:
    return _proof.read_json(root, path, jsonc=jsonc, max_bytes=_MAX_JSON_BYTES)


def _catalog_head(catalog: Path) -> str:
    return _proof._catalog_head(catalog, max_bytes=_MAX_JSON_BYTES)


def _catalog_plugin(catalog: Path, plugin_root: str, name: str, entry: object) -> _CatalogPlugin | None:
    """The plugin's local catalog source, proven by its own manifest; None keeps normal acquisition."""
    from plugin_resolve.conventions import PLUGIN_MANIFEST_RELS, first_existing
    from plugin_resolve.inventory import _require_unlinked_path

    try:
        version = entry.get("version") if isinstance(entry, dict) else None
        raw_source = entry.get("source") if isinstance(entry, dict) else None
        if not (isinstance(version, str) and version and isinstance(raw_source, str) and raw_source.strip()):
            return None  # remote object sources are never compared locally
        relative = Path(plugin_root, raw_source.strip())
        if relative.anchor or ".." in relative.parts:
            return None
        source_dir = catalog / relative
        _require_unlinked_path(catalog, source_dir)
        manifest_path = first_existing(source_dir, PLUGIN_MANIFEST_RELS) if source_dir.is_dir() else None
        if manifest_path is None:
            return None
        manifest = _json(source_dir, manifest_path, jsonc=False)
        if manifest.get("name") != name or manifest.get("version") != version:
            return None
        return _CatalogPlugin(version=version, source_dir=source_dir.resolve(strict=True), rel_path=relative.as_posix())
    except Exception:
        return None


def _matching_ledger_versions(home: Path, marketplace: str, selected: frozenset[str]) -> dict[str, str]:
    """Selected plugins recorded in Copilot's ledger (which rejects duplicates), by recorded version."""
    from plugin_activation.state import inventory_identity, inventory_records

    config_path = home / "config.json"
    versions: dict[str, str] = {}
    for record in inventory_records(_json(home, config_path, jsonc=True), config_path) if selected else []:
        name, _, source = (inventory_identity(record) or "").rpartition("@")
        if source == marketplace and name in selected and isinstance(version := record.get("version"), str):
            versions[name] = version
    return versions


def read_refreshed_catalog(
    marketplace: str, *, cwd: Path | None, deadline: float | None = None, targets: Iterable[str] | None = None,
) -> RefreshedCatalog | None:
    """Read the just-refreshed catalog's proof, or None when unproven.

    Fails closed unless the marketplace is explicitly registered, exactly one cached
    network clone at a readable commit is the registered one, and every declaration
    names that origin with no selector. Every read is unlinked, bounded and strict.
    """
    try:
        from plugin_resolve import SETTINGS_RELS
        from plugin_resolve.inventory import _require_unlinked_path
        from plugin_resolve.marketplace import marketplace_manifest_path
        from plugin_resolve.remote_identity import normalize_remote

        limit = monotonic() + _PROOF_BUDGET_S if deadline is None else deadline
        effective_cwd = cwd or Path.cwd()
        environment = {**os.environ, **dict(_auth.child_environment(cwd).get("env", {}))}
        home, cache = _unlinked_inventory_paths(effective_cwd, environment)
        declared: list[object] = []

        def declare(root: Path, path: Path, *, jsonc: bool) -> bool:
            # Strict on purpose: the fail-safe settings readers cannot prove the child's
            # catalog authority. An explicitly present entry (even null) is a declaration.
            if not os.path.lexists(path):
                return True
            entries = _json(root, path, jsonc=jsonc).get("extraKnownMarketplaces", {})
            if not isinstance(entries, dict):
                return False
            if marketplace in entries:
                declared.append(entries[marketplace])
            return True

        if not all(declare(effective_cwd, effective_cwd.joinpath(*rel), jsonc=False) for rel in SETTINGS_RELS):
            return None
        user_start = len(declared)
        if not all(declare(home, home / name, jsonc=True) for name in ("settings.json", "settings.local.json")):
            return None
        if not declared:
            return None  # a cached clone nobody registered is never an authority
        registration = declared[-1] if len(declared) > user_start else None
        root = cache / "marketplaces"
        _require_unlinked_path(cache, root)
        named = []
        with os.scandir(root) as entries:
            for entry in entries:  # streaming scan so the deadline bounds even a huge cache directory
                if monotonic() >= limit:
                    return None
                candidate = Path(entry.path)
                manifest = marketplace_manifest_path(candidate)
                if manifest is not None and _json(root, manifest, jsonc=False).get("name") == marketplace:
                    named.append((candidate, manifest))
        matches = sorted(named)
        # Read each same-named clone's origin once, bounded; an unreadable or ambiguous config fails closed.
        origins: dict[Path, str | None] = {}
        for candidate, _ in matches:
            if monotonic() >= limit:
                return None
            origins[candidate] = _bounded_origin_url(candidate, max_bytes=_MAX_JSON_BYTES)
        source = registration.get("source") if isinstance(registration, dict) else None
        if len(matches) > 1 and isinstance(source, dict) and source.get("source") in ("github", "git"):
            # Narrow stale same-named clones to the registered one, as catalog selection does.
            selected = [
                match for match in matches
                if (raw := origins[match[0]]) and (norm := normalize_remote(raw)) and _matches_remote_origin(source, norm, raw)
            ]
            repo = source.get("repo")
            if source.get("source") == "github" and len(selected) > 1 and isinstance(repo, str):
                slug = repo.strip("/").replace("/", "-").casefold()
                native = [match for match in selected if match[0].name.casefold() == slug]
                selected = native if len(native) == 1 else selected
            matches = selected if len(selected) == 1 else matches
        if len(matches) != 1:
            return None
        catalog, manifest = matches[0]
        raw_origin = origins[catalog] or ""
        origin = normalize_remote(raw_origin)
        if origin is None or not origin.startswith("network:") or not all(
            _matches_remote_origin(entry.get("source") if isinstance(entry, dict) else None, origin, raw_origin)
            for entry in declared
        ):
            return None
        head = _catalog_head(catalog)
        document = _json(catalog, manifest, jsonc=False)
        entries, metadata = document.get("plugins", []), document.get("metadata", {})
        plugin_root = metadata.get("pluginRoot", "") if isinstance(metadata, dict) else None
        if not isinstance(entries, list) or not isinstance(plugin_root, str) or (
            Path(plugin_root).anchor or ".." in Path(plugin_root).parts
        ):
            return None
        raw_names = [entry.get("name") if isinstance(entry, dict) else None for entry in entries]
        names = [name for name in raw_names if isinstance(name, str) and name]
        if len(names) != len(entries) or len(set(names)) != len(names):
            return None
        # Only the context's targets already installed at their catalog version are worth proving.
        wanted = None if targets is None else _matching_ledger_versions(home, marketplace, frozenset(targets))
        if wanted is not None and not wanted:
            return None  # nothing selected can skip: no source walk and no Git process
        plugins: dict[str, _CatalogPlugin] = {}
        for name, entry in zip(names, entries):
            if monotonic() >= limit:
                return None
            if wanted is not None and name not in wanted:
                continue
            plugin = _catalog_plugin(catalog, plugin_root, name, entry)
            if plugin is not None and (wanted is None or plugin.version == wanted[name]):
                plugins[name] = plugin
        if wanted is not None and not plugins:
            return None
        manifest_rel = manifest.relative_to(catalog).as_posix()
        # Stat evidence taken before one Git proof (a deleted tracked file leaves HEAD alone) and
        # rechecked after it lets every later payload check reuse that proof with no Git process.
        checkout = _checkout_fingerprints(catalog, manifest)
        for name, plugin in list(plugins.items()):
            if (snapshot := _snapshot_source_tree(plugin.source_dir, limit, clock=monotonic)) is None:
                return None
            plugins[name] = dataclasses.replace(plugin, file_fingerprints=snapshot)
        if not _checkout_matches_commit(
            catalog, head, [manifest_rel, *(plugin.rel_path for plugin in plugins.values())],
            deadline=limit, environment=environment, clock=monotonic, origin=raw_origin,
        ) or _catalog_head(catalog) != head or _checkout_fingerprints(catalog, manifest) != checkout:
            return None
        return RefreshedCatalog(
            marketplace=marketplace, home=home, cache=cache, catalog_root=catalog.resolve(strict=True),
            manifest_rel=manifest_rel, origin=origin, raw_origin=raw_origin, head=head, plugins=plugins,
            checkout_fingerprints=checkout,
        )
    except Exception:
        return None


class CatalogSnapshots:
    """Each context's refresh outcome and the catalog proof read right after it.

    A later failed, unproven or different refresh of the same cache retires earlier proofs.
    """

    def __init__(self) -> None:
        self.refreshed: dict[Path | None, bool] = {}
        self._catalogs: dict[Path | None, RefreshedCatalog | None] = {}

    def record(
        self, context: Path | None, refreshed: bool, *, prove: bool = True, targets: Iterable[str] | None = None,
    ) -> bool:
        """Record one refresh outcome; ``prove`` reads the proof for ``targets`` immediately."""
        from . import reconcile

        self.refreshed[context] = bool(refreshed)
        options: dict[str, Any] = (
            {"targets": targets} if targets is not None and _accepts_keyword(read_refreshed_catalog, "targets") else {}
        )
        catalog = read_refreshed_catalog(reconcile.MARKETPLACE, cwd=context, **options) if refreshed and prove else None
        # A failed or unproven (pinned or promoted) refresh may also have rewritten the shared cache.
        for other, previous in list(self._catalogs.items()):
            if previous is not None and (
                # Any clone in the same marketplace cache counts: selection can move between clones.
                catalog is None
                or (previous.catalog_root.parent == catalog.catalog_root.parent and previous.generation != catalog.generation)
            ):
                self._catalogs[other] = None
        self._catalogs[context] = catalog
        return bool(refreshed)

    def catalog(self, context: Path | None) -> RefreshedCatalog | None:
        return self._catalogs.get(context)


def _with_payload_phase(cwd: Path | None, action: Callable[[], _T]) -> _T:
    """Run an auth preparation step, re-entering ``payload_refresh`` after an uncached auth report."""
    auth_session = _auth._current.get()
    previous_report = auth_session.reports.get(cwd) if auth_session is not None else None
    result = action()
    # Cached reports do not enter a new auth phase or split payload timing.
    current_report = auth_session.reports.get(cwd) if auth_session is not None else None
    if current_report is not None and current_report is not previous_report and current_report.results:
        update_events.enter("payload_refresh")
    return result


def _accepts_keyword(function: Callable[..., Any], name: str) -> bool:
    """Whether ``function`` (possibly a test double) declares keyword ``name``."""
    try:
        return name in inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False


def catalog_skip_options(
    update_one: Callable[..., str], snapshots: CatalogSnapshots, *, allow: bool,
) -> Callable[[Path | None, bool], dict[str, Any]]:
    """Per-target skip options: only an unpromoted context's own snapshot, never with --force."""
    accepts = allow and _accepts_keyword(update_one, "refreshed_catalog")

    def options(context: Path | None, promoted: bool) -> dict[str, Any]:
        catalog = snapshots.catalog(context) if accepts and not promoted else None
        return {} if catalog is None else {"refreshed_catalog": catalog}

    return options


def promoted_contexts(
    contexts: Iterable[Path | None], *, fallback_resolver: Callable[[], Path | None], retired: set[Path | None],
) -> AbstractContextManager[dict[Path | None, Path | None]]:
    """Promoted acquisition contexts, recording retired overlays into ``retired`` when supported."""
    from . import promoted_footprint_overlay

    contexts_fn = promoted_footprint_overlay.promoted_acquisition_contexts
    if _accepts_keyword(contexts_fn, "retired"):
        return contexts_fn(contexts, fallback_resolver=fallback_resolver, retired=retired)
    return contexts_fn(contexts, fallback_resolver=fallback_resolver)


def peer_refresh_options(update_registered: Callable[..., bool], *, fallback: bool, force: bool) -> dict[str, Any]:
    """Options for the peer payload step; --force never trusts a catalog match."""
    options: dict[str, Any] = {} if fallback else {"allow_project_fallback": False}
    if force and _accepts_keyword(update_registered, "allow_payload_skip"):
        options["allow_payload_skip"] = False
    return options


def refresh_and_acquire_engine(
    context: Path | None, update_registered: Callable[..., bool], peer_options: dict[str, Any], *,
    upfront: bool, force: bool, targets: Iterable[str] | None = None,
) -> str:
    """Acquire the engine payload, refreshing its marketplace once up front.

    The refresh runs inside acquisition after activation recovery, under its one promoted
    lease, and is shared with the peer step; a promoted context is left to the peer step.
    """
    from . import reconcile, update_cli, update_runtime

    retired: set[Path | None] = set()
    options: dict[str, Any] = {"retired": retired} if _accepts_keyword(acquire, "retired") else {}
    if (
        upfront and _accepts_keyword(update_registered, "pre_refreshed_contexts")
        and _accepts_keyword(acquire, "on_unpromoted")
    ):
        snapshots = CatalogSnapshots()

        def refresh_engine() -> RefreshedCatalog | None:
            _with_payload_phase(context, lambda: _auth.prepare_marketplace(context, required=True))
            refresh = update_cli._core_helper("_refresh_marketplace", update_cli._refresh_marketplace)
            snapshots.record(
                context, refresh(reconcile.MARKETPLACE, cwd=context), prove=not force and not retired, targets=targets,
            )
            # Even a failed refresh is shared: the peer step neither retries it nor skips against it.
            peer_options["pre_refreshed_contexts"] = snapshots
            return snapshots.catalog(context)

        options["on_unpromoted"] = refresh_engine
        if _accepts_keyword(acquire, "fallback_resolver"):
            options["fallback_resolver"] = update_cli._core_helper(
                "_project_update_context", update_runtime._project_update_context,
            )
    copilot = update_cli._resolve_copilot() or "copilot"
    status = acquire("agent-worktrees", "copilot-extensions", copilot, cwd=context, engine=True, **options)
    # Retiring a promoted overlay (up front or while acquiring) forces native acquisition for peers.
    if retired and _accepts_keyword(update_registered, "allow_payload_skip"):
        peer_options["allow_payload_skip"] = False
    return status


def acquire_payload(
    name: str, marketplace: str, copilot: str, *, cwd: Path | None, refreshed_catalog: RefreshedCatalog | None,
) -> str:
    """Acquire one payload, passing catalog versions only when a skip is licensed."""
    if refreshed_catalog is None:
        return acquire(name, marketplace, copilot, cwd=cwd)
    return acquire(name, marketplace, copilot, cwd=cwd, refreshed_catalog=refreshed_catalog)


def _current_in_catalog(name: str, marketplace: str, cwd: Path | None, catalog: RefreshedCatalog, *, deadline: float = float("inf")) -> bool:
    """Whether the payload owner proves the complete installed payload is the catalog source.

    Copilot's single ledger record must carry the catalog's version, origin, a source
    digest and this home's installed directory; the cache must stay at its refreshed
    commit; and the installed tree must equal the source tree byte for byte.
    """
    from plugin_activation.state import inventory_identity, inventory_records
    from plugin_resolve.conventions import PLUGIN_MANIFEST_RELS, first_existing
    from plugin_resolve.inventory import _require_unlinked_path

    try:
        expected = catalog.plugins.get(name)
        # One home, resolved like the catalog read (a relative COPILOT_HOME is cwd-relative).
        environment = {**os.environ, **dict(_auth.child_environment(cwd).get("env", {}))}
        home, cache = _unlinked_inventory_paths(cwd or Path.cwd(), environment)
        if catalog.marketplace != marketplace or expected is None or (home, cache) != (catalog.home, catalog.cache) or (
            monotonic() >= deadline
        ):
            return False
        config_path = home / "config.json"
        config = _json(home, config_path, jsonc=True)
        identity = f"{name}@{marketplace}"
        records = [record for record in inventory_records(config, config_path) if inventory_identity(record) == identity]
        if len(records) != 1:
            return False
        record = records[0]
        digest = record.get("source_sha")
        if (
            record.get("version") != expected.version
            or not _matches_remote_origin(record.get("installed_source"), catalog.origin, catalog.raw_origin)
            or not isinstance(digest, str) or not _SOURCE_DIGEST.fullmatch(digest)
        ):
            return False
        installed = home / "installed-plugins" / marketplace / name
        _require_unlinked_path(home, installed)
        if not installed.is_dir() or not _ledger_names(record.get("cache_path"), home, installed.resolve(strict=True)):
            return False
        manifest_path = first_existing(installed, PLUGIN_MANIFEST_RELS)
        if manifest_path is None:
            return False
        manifest = _json(installed, manifest_path, jsonc=False)
        if manifest.get("name") != name or manifest.get("version") != expected.version:
            return False
        def unchanged() -> bool:  # the cache still holds what the refresh's one Git proof saw
            return _catalog_head(catalog.catalog_root) == catalog.head and (
                not catalog.checkout_fingerprints or catalog.checkout_fingerprints == _checkout_fingerprints(
                    catalog.catalog_root, catalog.catalog_root / catalog.manifest_rel,
                )
            )

        if not unchanged():
            return False  # another refresh moved the shared cache since this snapshot
        _require_unlinked_path(catalog.catalog_root, expected.source_dir)
        snapshot = {} if expected.file_fingerprints is None else {"expected_source": expected.file_fingerprints}
        # Recheck after the walk: a concurrent refresh may have moved the cache mid-compare.
        return (
            _payload_trees_match(expected.source_dir, installed, deadline, clock=monotonic, **snapshot)
            and monotonic() < deadline and unchanged()
        )
    except Exception:
        return False


def acquire(
    name: str, marketplace: str, copilot: str, *,
    cwd: Path | None = None, engine: bool = False,
    refreshed_catalog: RefreshedCatalog | None = None,
    retired: set[Path | None] | None = None,
    on_unpromoted: Callable[[], RefreshedCatalog | None] | None = None,
    fallback_resolver: Callable[[], Path | None] | None = None,
) -> str:
    """Recover original activation before selecting or running either acquisition verb.

    Engine contexts whose promoted overlay retires are added to ``retired``; ``on_unpromoted``
    (the upfront refresh) runs after activation recovery, under the same lease, if unpromoted.
    """
    from . import activation_preservation, promoted_footprint_overlay, update_runtime

    retired_contexts: set[Path | None] = set() if retired is None else retired
    started = monotonic()
    try:
        # Recover activation in the effective Copilot home without preparing marketplace auth
        # before promoted_contexts or coupling custody to the optional cache-root proof.
        # One absolute home serves both custody and the child, even from a remapped promoted context.
        raw_home = os.environ.get("COPILOT_HOME")
        bound_home = ((cwd or Path.cwd()) / Path(raw_home)).resolve() if raw_home else None
        guard = (
            activation_preservation.activation_custody(home=bound_home)
            if bound_home is not None else activation_preservation.activation_custody()
        )
        home_option: dict[str, Any] = (
            {"copilot_home": bound_home} if bound_home is not None and _accepts_keyword(_acquire, "copilot_home") else {}
        )
        with guard as custody:
            if engine and marketplace == "copilot-extensions":
                with promoted_contexts(
                    [cwd], fallback_resolver=fallback_resolver or update_runtime._project_update_context,
                    retired=retired_contexts,
                ) as effective_contexts:
                    if on_unpromoted is not None and cwd not in effective_contexts:
                        refreshed_catalog = on_unpromoted()
                    effective_cwd = effective_contexts.get(cwd, cwd)
                    return _acquire(
                        name, marketplace, copilot,
                        cwd=effective_cwd, engine=engine,
                        started=started, custody=custody,
                        # A promoted context, even stamped in place or just retired, never licenses a skip.
                        refreshed_catalog=(
                            refreshed_catalog if cwd not in effective_contexts and not retired_contexts else None
                        ),
                        **home_option,
                    )
            return _acquire(
                name, marketplace, copilot, cwd=cwd, engine=engine,
                started=started, custody=custody, refreshed_catalog=refreshed_catalog, **home_option,
            )
    except (
        activation_preservation.PluginStateError, promoted_footprint_overlay.PromotedFootprintOverlayError, OSError,
    ) as error:
        status = f"plugin state error: {update_events.bounded(str(error), 200)}"
        output.warn(f"{name}: {status}")
        return status


def _run_revalidated(
    *args: Any, revalidate: Callable[[], None], started: float, **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    from . import activation_preservation, installer_run

    deadline = monotonic() + kwargs["timeout"]
    try:
        revalidate()
    except (ValueError, OSError, RuntimeError) as error:
        raise installer_run.InstallerLaunchError(
            "payload selection changed before acquisition"
        ) from error
    now = monotonic()
    reserve = activation_preservation.SETTLEMENT_RETRY_RESERVE_S + (
        installer_run._REAP_GRACE_S if _WINDOWS else _POSIX_CLEANUP_S
    )
    kwargs["timeout"] = min(deadline - now, _TOTAL_BUDGET_S - (now - started) - reserve)
    if kwargs["timeout"] <= 0:
        raise installer_run.InstallerLaunchError("payload acquisition budget exhausted")
    if _WINDOWS:
        kwargs["native_write_deadline"] = now + kwargs["timeout"]
    return _run_update(*args, **kwargs)


def acquire_missing(
    name: str, marketplace: str, copilot: str, *, cwd: Path,
    revalidate: Callable[[], None], copilot_home: Path,
) -> str:
    """Install one explicitly selected missing payload, without updating peers."""
    from . import activation_preservation, installer_run

    copilot_home = copilot_home.resolve()
    started = monotonic()

    def checked_runner(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _run_revalidated(*args, revalidate=revalidate, started=started, **kwargs)

    try:
        with activation_preservation.activation_custody(home=copilot_home) as custody:
            remaining = _TOTAL_BUDGET_S - (monotonic() - started)
            if remaining <= 0:
                return "payload acquisition budget exhausted"
            result = _run_install(
                [copilot, "plugin", "install", f"{name}@{marketplace}"],
                f"{name}@{marketplace}", cwd=cwd,
                timeout=min(_ATTEMPT_TIMEOUT_S, remaining), custody=custody,
                runner=checked_runner,
                env={**os.environ, "COPILOT_HOME": str(copilot_home)},
            )
    except (
        activation_preservation.PluginStateError, installer_run.InstallerCleanupError,
        installer_run.InstallerLaunchError, installer_run.InstallerActivityError,
        subprocess.TimeoutExpired, OSError,
    ) as error:
        output.warn(f"{name}: {update_events.bounded(str(error), 200)}")
        return "payload acquisition failed"
    if result.returncode:
        output.warn(update_events.bounded(
            "\n".join((result.stdout, result.stderr)), 200, tail=True,
        ))
        return f"payload install failed (exit {result.returncode})"
    return "OK (installed)"


def acquire_prepared(
    source: str, definition: dict[str, Any], copilot: str, *, cwd: Path,
    staging: Path, revalidate: Callable[[], None],
) -> str:
    """Compose the existing isolated source installer with owned execution."""
    from plugin_resolve.preparation import prepare_payload
    from plugin_resolve.plugin_auth import plugin_management_environment
    from . import activation_preservation, installer_run

    started = monotonic()
    auth_context = cwd

    def authentication(
        definition: dict[str, Any], environment: Mapping[str, str], context: Path,
    ) -> dict[str, str]:
        if not _auth.marketplace_auth_enabled(context, source.rpartition("@")[2]):
            return dict(environment)
        return plugin_management_environment(definition, environment, context)

    def run(
        argv: list[str], *, env: Mapping[str, str], cwd: Path, timeout: float,
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        remaining = min(timeout, _TOTAL_BUDGET_S - (monotonic() - started))
        if remaining <= 0:
            raise installer_run.InstallerLaunchError("payload acquisition budget exhausted")

        def checked(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return _run_revalidated(*args, revalidate=revalidate, started=started, **kwargs)

        with activation_preservation.activation_custody(home=Path(env["COPILOT_HOME"])) as custody:
            return _run_install(
                argv, source, cwd=cwd, timeout=remaining, env=env,
                custody=custody, runner=checked, auth_context=auth_context,
            )

    prepare_payload(
        source, definition, staging=staging, repo=cwd,
        copilot_command=(copilot,), environment=dict(os.environ),
        runner=run, check_cancelled=revalidate, authentication=authentication,
    )
    return "OK (prepared)"


def _acquire(
    name: str, marketplace: str, copilot: str, *,
    cwd: Path | None, engine: bool, started: float,
    custody: ActivationCustody | None = None,
    refreshed_catalog: RefreshedCatalog | None = None,
    copilot_home: Path | None = None,
) -> str:
    """Attempt at most twice within one target budget, re-inspecting each time.

    A completed command's explicit transport/contention failure may retry after
    backoff. Missing Copilot ledger entries may use activation-preserving
    install. Unknown failures and authority/integrity refusals stop. A timeout
    may retry only after a Windows update's owned Job is confirmed empty.
    Install and POSIX timeouts cannot license another writer.
    """
    from . import activation_preservation, installer_run, reconcile
    from .update_runtime import describe_copilot_spawn_error

    blocked = _with_payload_phase(cwd, lambda: _auth.blocked(cwd, marketplace))
    if blocked:
        return "auth_required"
    if refreshed_catalog is not None:
        # The optional proof is capped and leaves a full attempt plus its cleanup and settlement reserve.
        reserve = (installer_run._REAP_GRACE_S if _WINDOWS else _POSIX_CLEANUP_S) + activation_preservation.SETTLEMENT_RETRY_RESERVE_S
        deadline = min(monotonic() + _PROOF_BUDGET_S, started + _TOTAL_BUDGET_S - _ATTEMPT_TIMEOUT_S - reserve)
        if _current_in_catalog(name, marketplace, cwd, refreshed_catalog, deadline=deadline):
            return "OK (current)"
    ref = f"{name}@{marketplace}"
    missing_ledger_pattern = re.compile(
        rf"\bplugin\s+['\"`]?{re.escape(name)}(?:@{re.escape(marketplace)})?"
        r"['\"`]?\s+(?:is\s+)?not installed\b",
        re.IGNORECASE,
    )
    repair_ledger = False
    status = "payload acquisition budget exhausted"
    for attempt in range(2):
        remaining = _TOTAL_BUDGET_S - (monotonic() - started)
        if remaining <= 0:
            return status
        installed = reconcile.core_installed_payload_dir(name) is not None
        verb = "update" if engine or (installed and not repair_ledger) else "install"
        if _WINDOWS:
            remaining -= installer_run._REAP_GRACE_S
            if verb == "install":
                remaining -= activation_preservation.SETTLEMENT_RETRY_RESERVE_S
            if remaining <= 0:
                return status
        else:
            remaining -= _POSIX_CLEANUP_S + activation_preservation.SETTLEMENT_RETRY_RESERVE_S
            if remaining <= 0:
                return status
        argv = [copilot, "plugin", verb, ref]
        timeout = min(_ATTEMPT_TIMEOUT_S, remaining)
        environment = cast(_Environment, _auth.child_environment(cwd))
        if copilot_home is not None:  # the home custody recovered, not one relative to a remapped cwd
            base = environment["env"] if "env" in environment else os.environ
            environment = {"env": {**base, "COPILOT_HOME": str(copilot_home)}}
        native_options: _NativeDeadline = (
            {"native_write_deadline": started + _TOTAL_BUDGET_S - installer_run._REAP_GRACE_S}
            if _WINDOWS and installed else {}
        )
        try:
            result = (
                _run_install(argv, ref, cwd=cwd, timeout=timeout, custody=custody, **environment)
                if verb == "install" else _auth.run_acquisition(
                    _run_update, argv, context=cwd, marketplace=marketplace,
                    cwd=cwd, timeout=timeout, **environment,
                    **native_options,
                )
            )
        except activation_preservation.PluginStateError as error:
            status = f"plugin state error: {update_events.bounded(str(error), 200)}"
            output.warn(f"{name}: {status}")
            return status
        except installer_run.InstallerCleanupError as error:
            status = f"payload cleanup failed: {update_events.bounded(str(error), 200)}"
            output.warn(f"{name}: {status}")
            return status
        except installer_run.InstallerLaunchError as error:
            status = f"payload launch failed: {update_events.bounded(str(error), 200)}"
            output.warn(f"{name}: {status}")
            return status
        except installer_run.InstallerActivityError as error:
            status = f"payload activity observation failed: {update_events.bounded(str(error), 200)}"
            output.warn(f"{name}: {status}")
            return status
        except subprocess.TimeoutExpired as error:
            refusal = (
                _refusal_reason(error.output or "")
                if isinstance(error, _QuiescentPayloadTimeout) else None
            )
            if refusal:
                status = f"plugin {verb} timed out after refusal ({refusal})"
                output.warn(f"{name}: {status}")
                return status
            if verb == "install" and isinstance(error, _QuiescentPayloadTimeout):
                output.warn(
                    f"Plugin install for {name} timed out after confirmed cleanup and "
                    "activation restoration; automatic install replay remains disabled"
                )
                return "timed out"
            if verb != "update" or not isinstance(error, _QuiescentPayloadTimeout):
                output.warn(
                    f"Plugin {verb} for {name} timed out; automatic retry is blocked "
                    "because payload subprocess descendant cleanup is not proven"
                )
                return "timed out"
            status, retryable, missing_ledger = "timed out", True, False
        except OSError as error:
            if verb == "install":
                status = (
                    "plugin install or activation restoration failed: "
                    f"{update_events.bounded(str(error), 200)}"
                )
                output.warn(f"{name}: {status}")
                return status
            detail = describe_copilot_spawn_error(error, cwd=cwd)
            status = update_events.bounded(detail, 200)
            retryable = getattr(error, "winerror", None) in (32, 33)
            missing_ledger = False
        else:
            if result.returncode == 0:
                for line in result.stdout.strip().splitlines():
                    output.ok(update_events.redact(line))
                return "OK (installed)" if verb == "install" else "OK"
            detail = "\n".join(
                value for value in (result.stdout.strip(), result.stderr.strip()) if value
            )
            refusal_reason = _refusal_reason(detail)
            refused = refusal_reason is not None
            contention = _contention_marker(detail)
            failure = f"failed ({contention}, exit {result.returncode})" if contention else (
                f"failed (exit {result.returncode})"
            )
            reason = f"refused ({refusal_reason}, exit {result.returncode})" if refused else (
                failure
            )
            status = f"plugin {verb} {reason}: {update_events.bounded(detail, 200, tail=True)}"
            if verb == "install" and result.returncode == installer_run._WATCHDOG_EXIT:
                output.warn(f"{name}: {status}; automatic install-timeout replay remains disabled")
                return status
            missing_ledger = (
                not engine and verb == "update" and not refused
                and bool(missing_ledger_pattern.search(detail))
            )
            retryable = not refused and (
                bool(_TRANSIENT.search(detail)) or contention is not None
            )

        if attempt == 1 or not (retryable or missing_ledger):
            output.warn(f"{name}: {status}")
            return status
        # Retain the failed attempt as advisory history. The outer acquisition
        # owner records the final required outcome, including a recovered one.
        update_events.record("payload_refresh", ref, status, required=False, changed=False)
        repair_ledger = missing_ledger
        if missing_ledger:
            output.info(f"{name}: missing plugin ledger entry; retrying activation-preserving install")
        else:
            output.warn(f"{name}: {status}; retrying after {_BACKOFF_S:g}s")
            sleep(_BACKOFF_S)
    return status
