"""Bounded payload acquisition recovery, never an installer retry scheduler."""

from __future__ import annotations

import inspect
import os
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, TypedDict, cast

from . import output, update_events, update_auth_context as _auth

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


def read_refreshed_catalog_versions(
    marketplace: str, *, cwd: Path | None,
) -> dict[str, str] | None:
    """Return the refreshed catalog's plugin versions, or None when unproven.

    Fails closed unless exactly one cached catalog is the registered one and
    every repository settings declaration of ``marketplace`` is a remote
    source naming that same catalog origin (a local or promoted override is
    never a version authority).
    """
    try:
        from plugin_resolve import SETTINGS_RELS
        from plugin_resolve.inventory import (
            _cached_origin_url, _require_unlinked_path, _select_registered_catalogs, inventory_paths,
        )
        from plugin_resolve.marketplace import marketplace_manifest_path
        from plugin_resolve.registration import _settings_document, strict_json
        from plugin_resolve.remote_identity import normalize_remote

        effective_cwd = cwd or Path.cwd()
        environment = {**os.environ, **dict(_auth.child_environment(cwd).get("env", {}))}
        home, cache = inventory_paths(effective_cwd, environment)
        declared: list[object] = []

        def declare(path: Path, *, jsonc: bool) -> bool:
            # Strict parsing on purpose: the fail-safe read_repo_settings (which swallows
            # corrupt JSON and drops explicit null) and the parent-environment
            # update_auth_sources.settings() cannot prove the child's catalog authority.
            # An explicitly present entry (even null) is a declaration to validate.
            if not path.exists():
                return True
            document = _settings_document(path, jsonc_header=True) if jsonc else strict_json(path)
            entries = document.get("extraKnownMarketplaces", {})
            if not isinstance(entries, dict):
                return False
            if marketplace in entries:
                declared.append(entries[marketplace])
            return True

        repository = [effective_cwd.joinpath(*rel) for rel in SETTINGS_RELS]
        if not all(declare(path, jsonc=False) for path in repository):
            return None
        user_start = len(declared)
        if not all(declare(home / name, jsonc=True) for name in ("settings.json", "settings.local.json")):
            return None
        registration = declared[-1] if len(declared) > user_start else None
        root = cache / "marketplaces"
        # A linked catalog, manifest or origin config is never a version authority.
        _require_unlinked_path(cache, root)
        matches = []
        for candidate in sorted(root.iterdir()):
            manifest = marketplace_manifest_path(candidate)
            if manifest is None:
                continue
            _require_unlinked_path(root, manifest)
            if strict_json(manifest).get("name") == marketplace:
                matches.append((candidate, manifest))
        matches = _select_registered_catalogs(marketplace, registration, matches)
        if len(matches) != 1:
            return None
        catalog, manifest = matches[0]
        _require_unlinked_path(catalog, catalog / ".git" / "config")
        # Only a cache cloned from a network remote is a version authority.
        origin = normalize_remote(_cached_origin_url(catalog) or "")
        if origin is None or not origin.startswith("network:"):
            return None
        # Every repository and user declaration must name exactly that origin with
        # no path/ref/sha/subdirectory selector; anything else never licenses a skip.
        for entry in declared:
            source = entry.get("source") if isinstance(entry, dict) else None
            if not isinstance(source, dict):
                return None
            kind = source.get("source")
            key = "repo" if kind == "github" else "url"
            location = source.get(key)
            if kind not in ("github", "git") or set(source) != {"source", key} or not isinstance(location, str):
                return None
            expected = normalize_remote(
                f"https://github.com/{location}.git" if kind == "github" else location,
            )
            if expected is None or (
                expected.casefold() != origin.casefold() if kind == "github" else expected != origin
            ):
                return None
        versions: dict[str, str] = {}
        seen: set[str] = set()
        for plugin in strict_json(manifest).get("plugins", []):
            name = plugin.get("name") if isinstance(plugin, dict) else None
            if not isinstance(name, str) or not name or name in seen:
                return None
            seen.add(name)
            version = plugin.get("version")
            if isinstance(version, str) and version:
                versions[name] = version
        return versions
    except Exception:
        return None


def _accepts_keyword(function: Callable[..., Any], name: str) -> bool:
    """Whether ``function`` (possibly a test double) declares keyword ``name``."""
    try:
        return name in inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False


def catalog_skip_options(
    update_one: Callable[..., str], refreshed: list[Path | None], *, allow: bool,
) -> Callable[[Path | None, bool], dict[str, Any]]:
    """Per-target payload options licensing a catalog version skip; fail closed.

    --force passes ``allow=False`` (payload repair never trusts a version match),
    and only a successfully refreshed context without a promoted override (even an
    in-place one) may license a skip.
    """
    from . import reconcile

    accepts = allow and _accepts_keyword(update_one, "catalog_versions")
    catalogs: dict[Path | None, dict[str, str] | None] = {}

    def options(context: Path | None, promoted: bool) -> dict[str, Any]:
        if not accepts or context not in refreshed or promoted:
            return {}
        if context not in catalogs:
            catalogs[context] = read_refreshed_catalog_versions(reconcile.MARKETPLACE, cwd=context)
        catalog = catalogs[context]
        return {} if catalog is None else {"catalog_versions": catalog}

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
    """Options for the peer payload step; --force never trusts a catalog version match."""
    options: dict[str, Any] = {} if fallback else {"allow_project_fallback": False}
    if force and _accepts_keyword(update_registered, "allow_version_skip"):
        options["allow_version_skip"] = False
    return options


def refresh_and_acquire_engine(
    context: Path | None, update_registered: Callable[..., bool], peer_options: dict[str, Any], *,
    upfront: bool, force: bool,
) -> str:
    """Acquire the engine payload, refreshing its marketplace once up front.

    The refresh runs under the promoted-footprint isolation acquisition uses, so a
    promoted local footprint is refreshed in place, and the peer step reuses it.
    A promoted override (even in place) stays inside its lease: it is neither
    shared with the peer step nor licenses a skip; nor does --force.
    """
    from . import activation_preservation, promoted_footprint_overlay, reconcile, update_cli, update_runtime

    catalog = None
    retired: set[Path | None] = set()
    if upfront and _accepts_keyword(update_registered, "pre_refreshed_contexts"):
        try:
            with promoted_contexts(
                [context], retired=retired,
                fallback_resolver=update_cli._core_helper("_project_update_context", update_runtime._project_update_context),
            ) as effective_contexts:
                effective = effective_contexts.get(context, context)
                _auth.prepare_marketplace(effective, required=True)
                update_events.enter("payload_refresh")
                refresh = update_cli._core_helper("_refresh_marketplace", update_cli._refresh_marketplace)
                refreshed = refresh(reconcile.MARKETPLACE, cwd=effective)
        except (
            activation_preservation.PluginStateError, promoted_footprint_overlay.PromotedFootprintOverlayError, OSError,
        ) as error:
            status = f"plugin state error: {update_events.bounded(str(error), 200)}"
            output.warn(f"agent-worktrees: {status}")
            return status
        # Only a successful refresh is shared; a failed one is retried by the peer step.
        if refreshed and context not in effective_contexts:
            peer_options["pre_refreshed_contexts"] = {context: True}
            if not force and not retired and _accepts_keyword(acquire, "catalog_versions"):
                catalog = read_refreshed_catalog_versions(reconcile.MARKETPLACE, cwd=context)
    copilot = update_cli._resolve_copilot() or "copilot"
    options: dict[str, Any] = {} if catalog is None else {"catalog_versions": catalog}
    if _accepts_keyword(acquire, "retired"):
        options["retired"] = retired
    status = acquire("agent-worktrees", "copilot-extensions", copilot, cwd=context, engine=True, **options)
    # Retiring a promoted overlay (up front or while acquiring) forces native acquisition for peers.
    if retired and _accepts_keyword(update_registered, "allow_version_skip"):
        peer_options["allow_version_skip"] = False
    return status


def acquire_payload(
    name: str, marketplace: str, copilot: str, *, cwd: Path | None, catalog_versions: Mapping[str, str] | None,
) -> str:
    """Acquire one payload, passing catalog versions only when a skip is licensed."""
    if catalog_versions is None:
        return acquire(name, marketplace, copilot, cwd=cwd)
    return acquire(name, marketplace, copilot, cwd=cwd, catalog_versions=catalog_versions)


def _current_in_catalog(
    name: str, marketplace: str, cwd: Path | None, catalog_versions: Mapping[str, str],
) -> bool:
    """Whether the installed payload and Copilot ledger already match the catalog."""
    from plugin_activation.state import inventory_identity, inventory_records, read_json_object
    from plugin_resolve.inventory import _require_unlinked_path, inventory_paths
    from plugin_resolve.registration import strict_json

    try:
        expected = catalog_versions.get(name)
        if not isinstance(expected, str) or not expected:
            return False
        # One home, resolved like the catalog read (a relative COPILOT_HOME is cwd-relative).
        environment = {**os.environ, **dict(_auth.child_environment(cwd).get("env", {}))}
        home, _ = inventory_paths(cwd or Path.cwd(), environment)
        manifest_path = home / "installed-plugins" / marketplace / name / "plugin.json"
        _require_unlinked_path(home, manifest_path)
        manifest = strict_json(manifest_path)
        if manifest.get("name") != name or manifest.get("version") != expected:
            return False
        config_path = home / "config.json"
        _, config = read_json_object(config_path, jsonc_header=True)
        identity = f"{name}@{marketplace}"
        return any(
            inventory_identity(record) == identity and record.get("version") == expected
            for record in inventory_records(config, config_path)
        )
    except Exception:
        return False


def acquire(
    name: str, marketplace: str, copilot: str, *,
    cwd: Path | None = None, engine: bool = False,
    catalog_versions: Mapping[str, str] | None = None,
    retired: set[Path | None] | None = None,
) -> str:
    """Recover original activation before selecting or running either acquisition verb.

    Raw contexts whose promoted overlay the engine acquisition retires are added to ``retired``.
    """
    from . import activation_preservation, promoted_footprint_overlay, update_runtime

    retired_contexts: set[Path | None] = set() if retired is None else retired
    started = monotonic()
    try:
        with activation_preservation.activation_custody() as custody:
            if engine and marketplace == "copilot-extensions":
                with promoted_contexts(
                    [cwd], fallback_resolver=update_runtime._project_update_context, retired=retired_contexts,
                ) as effective_contexts:
                    effective_cwd = effective_contexts.get(cwd, cwd)
                    return _acquire(
                        name, marketplace, copilot,
                        cwd=effective_cwd, engine=engine,
                        started=started, custody=custody,
                        # A promoted context, even stamped in place or just retired, never licenses a skip.
                        catalog_versions=(
                            catalog_versions if cwd not in effective_contexts and not retired_contexts else None
                        ),
                    )
            return _acquire(
                name, marketplace, copilot, cwd=cwd, engine=engine,
                started=started, custody=custody, catalog_versions=catalog_versions,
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
    catalog_versions: Mapping[str, str] | None = None,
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

    auth_session = _auth._current.get()
    previous_report = auth_session.reports.get(cwd) if auth_session is not None else None
    blocked = _auth.blocked(cwd, marketplace)
    # Cached reports do not enter a new auth phase or split payload timing.
    if (
        auth_session is not None
        and auth_session.reports.get(cwd) is not previous_report
        and auth_session.reports[cwd].results
    ):
        update_events.enter("payload_refresh")
    if blocked:
        return "auth_required"
    if catalog_versions is not None and _current_in_catalog(name, marketplace, cwd, catalog_versions):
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
