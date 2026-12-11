"""Target-side install/copy -> repository registration barrier."""

from __future__ import annotations

import base64
import contextlib
import functools
import hashlib
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import uuid
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, cast

from .conventions import REMOTE_MARKETPLACE_SOURCE_KINDS, LOCAL_MARKETPLACE_SOURCE_KINDS
from .marketplace import load_marketplace, marketplace_manifest_path
from .promoted_override import (
    MARKETPLACE_NAME as PROMOTED_MARKETPLACE_NAME,
    PromotedOverrideError,
    configured_promoted_footprint_root,
    resolve_promoted_marketplace_override,
)
from .payload import (
    publication_metadata, catalog_metadata, dependencies, plugin_manifest, report_diagnostic,
)
from .reflection import _plan_item, identity, selection_spec
from .registration import (
    _installation_home, _operator_settings, _settings_document,
    atomic_json, checkout_lock, register_prepared, strict_json,
)
from .settings import RepoPluginSettings, local_marketplace_path
from .inventory import inventory_paths, installed_item, inventory_item
from .execution import (
    GIT_REPOSITORY_SELECTORS, execution_environment, execution_executable, windows_batch_command,
)
from .target import bind_target
from .plugin_auth import plugin_management_environment, redact_plugin_credentials

from .inventory import _cached_origin_url, _require_unlinked_path
from .remote_identity import normalize_remote

_GIT_SELECTORS = GIT_REPOSITORY_SELECTORS
_NATIVE_CACHE_MARKER = ".native-cache-complete.json"


class _NativeCommandFailure(RuntimeError):
    """A native plugin command ran against the cache and failed."""


def _shareable(definition: dict[str, Any]) -> bool:
    """Only default-branch GitHub marketplaces are shared across preparations.

    Pinned (ref/sha), path and non-GitHub origins keep the per-preparation temporary cache,
    so a persisted cache never serves content that differs from what a declaration pins.
    """
    origin = definition.get("source")
    return (
        set(definition) == {"source"} and isinstance(origin, dict)
        and set(origin) == {"source", "repo"} and origin["source"] == "github"
        and isinstance(origin["repo"], str) and bool(origin["repo"])
    )


def _origin_matches(repo: str, url: str | None) -> bool:
    expected = normalize_remote(f"https://github.com/{repo}.git")
    actual = normalize_remote(url or "")
    return expected is not None and actual is not None and expected.casefold() == actual.casefold()


def _remove_tree(path: Path) -> None:
    def writable(function: Callable[..., Any], failed: str, *_: Any) -> None:
        # Git object files are read-only on Windows.
        os.chmod(failed, stat.S_IWRITE)
        function(failed)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=writable)
    else:
        shutil.rmtree(path, onerror=writable)


def _native_cache_fault(
    key_dir: Path, definition: dict[str, Any], environment: Mapping[str, str] | None,
) -> str | None:
    """Return why a persisted native cache cannot be reused, or None once its identity verifies."""
    cache = key_dir / "cache"
    try:
        if strict_json(key_dir / _NATIVE_CACHE_MARKER) != {"definition": definition}:
            return "incomplete-or-foreign-cache"
        clones = 0
        for clone in sorted((cache / "marketplaces").iterdir()):
            if not clone.is_dir():
                continue
            _require_unlinked_path(cache, clone)
            _require_unlinked_path(cache, clone / ".git" / "HEAD")
            if not _origin_matches(definition["source"]["repo"], _cached_origin_url(clone)):
                return "origin-mismatch"
            try:
                # --git-dir pins the clone's own repository: a clone without one must not
                # resolve through the enclosing repository's HEAD.
                _git(
                    clone, "--git-dir", str(clone / ".git"), "rev-parse", "--verify", "--quiet",
                    "HEAD^{commit}", environment=environment,
                )
            except (subprocess.SubprocessError, OSError, ValueError):
                return "unresolvable-head"
            clones += 1
    except (OSError, ValueError):
        return "unreadable-cache"
    return None if clones else "no-clone"


class _NativeCaches:
    """Default-branch GitHub marketplace caches persisted in the repository's common Git directory.

    Other origins keep one temporary cache per preparation, deleted when it ends.

    Every worktree of one repository shares a cache per marketplace origin, so a new
    worktree refreshes (fetches) an unchanged marketplace instead of re-cloning it. A cache
    is reused only after its recorded identity, origin and HEAD commit verify; otherwise it
    is discarded, or bypassed with a temporary cache. Each use holds the cache lock only
    around the native commands that need it, and every degradation is reported.
    """

    def __init__(
        self, stack: contextlib.ExitStack, base: Path, environment: Mapping[str, str] | None,
        outcomes: list[dict[str, Any]],
    ) -> None:
        self._stack = stack
        self._base = base
        self._environment = environment
        self._outcomes = outcomes
        self._refreshed: set[str] = set()
        self._temporary: dict[str, Path] = {}
        self._logger = logging.getLogger("plugin-resolve")

    @staticmethod
    def _key(definition: dict[str, Any]) -> str:
        # Short on purpose (Windows path budget); the marker records the full definition,
        # so a collision is discarded as a foreign cache rather than reused.
        return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()[:16]

    def _outcome(self, source: str, status: str, reason: str | None = None) -> None:
        self._outcomes.append({"source": source, "status": status, **({"reason": reason} if reason else {})})
        if reason:
            self._logger.warning("%s native marketplace cache: %s (%s)", source, status, reason)

    def _open(
        self, held: contextlib.ExitStack, key: str, source: str, definition: dict[str, Any],
    ) -> tuple[Path, bool]:
        key_dir = self._base / key
        _require_unlinked_path(self._base, key_dir, allow_missing=True)
        held.enter_context(checkout_lock(key_dir))
        root = key_dir / "cache"
        _require_unlinked_path(self._base, root, allow_missing=True)
        verified = False
        if root.exists() and any(root.iterdir()):
            fault = _native_cache_fault(key_dir, definition, self._environment)
            if fault is None:
                verified = True
            else:
                (key_dir / _NATIVE_CACHE_MARKER).unlink(missing_ok=True)
                _remove_tree(root)
                self._outcome(source, "native-cache-discarded", fault)
        root.mkdir(parents=True, exist_ok=True)
        return root, verified

    @contextlib.contextmanager
    def session(
        self, source: str, definition: dict[str, Any],
    ) -> Iterator[tuple[Path, bool, Callable[[], None]]]:
        """Yield the cache root, whether it needs a refresh first, and a way to invalidate it.

        Entered only when native commands will run; the lock covers just this use.
        """
        key = self._key(definition)
        key_dir = self._base / key
        with contextlib.ExitStack() as held:
            root = self._temporary.get(key)
            persisted = root is None and _shareable(definition)
            verified = False
            if persisted:
                try:
                    root, verified = self._open(held, key, source, definition)
                except (OSError, ValueError) as error:
                    persisted = False
                    self._outcome(source, "native-cache-unavailable", f"{type(error).__name__}: {error}")
            if root is None:
                # Ineligible origin, or the shared cache is unavailable: the original
                # per-preparation temporary cache, deleted when the preparation ends.
                root = self._temporary[key] = Path(self._stack.enter_context(
                    tempfile.TemporaryDirectory(prefix="copilot-venue-cache-"),
                ))
            refresh = persisted and verified and key not in self._refreshed
            if refresh:
                self._outcome(source, "native-cache-reused")

            def discard() -> None:
                if persisted:
                    with contextlib.suppress(OSError):
                        (key_dir / _NATIVE_CACHE_MARKER).unlink(missing_ok=True)
                        _remove_tree(key_dir / "cache")

            try:
                yield root, refresh, discard
            except (_NativeCommandFailure, subprocess.TimeoutExpired):
                # A native command ran against this cache and failed: drop it. Credential,
                # executable and cancellation errors never reach here, so they keep it.
                discard()
                raise
            if not persisted:
                return
            if not verified:
                try:
                    atomic_json(key_dir / _NATIVE_CACHE_MARKER, {"definition": definition})
                except OSError as error:
                    with contextlib.suppress(OSError):
                        (key_dir / _NATIVE_CACHE_MARKER).unlink(missing_ok=True)
                    self._outcome(
                        source, "native-cache-unverified",
                        f"completion marker not written: {type(error).__name__}: {error}",
                    )
                    return
            self._refreshed.add(key)


@contextlib.contextmanager
def _installation_workspace(*, retain_failed: bool) -> Iterator[str]:
    workspace = tempfile.TemporaryDirectory(prefix="copilot-venue-install-")
    directory = workspace.name
    cleanup = True
    try:
        yield directory
    except BaseException as error:
        if retain_failed:
            cleanup = False
            # Python 3.11 has no public keep-directory option.
            cast(Any, workspace)._finalizer.detach()
            if isinstance(error, Exception):
                raise RuntimeError(
                    f"{error}; native working directory retained: {directory}"
                ) from error
        raise
    finally:
        if cleanup:
            workspace.cleanup()


def _environment(environment: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if environment is None else environment
    return {key: value for key, value in source.items() if key not in GIT_REPOSITORY_SELECTORS}


def _failure(
    operation: str, source: str, result: subprocess.CompletedProcess[str],
    *, environment: Mapping[str, str] | None = None,
) -> RuntimeError:
    lines = []
    diagnostic = redact_plugin_credentials(result.stderr or result.stdout or "", environment or {})
    for line in diagnostic.splitlines()[:20]:
        line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", line)
        if re.search(r"authorization|bearer|token|secret|password|credential|gh[pousr]_|github_pat_|eyJ",
                     line, re.IGNORECASE):
            lines.append("[credential-bearing diagnostic redacted]")
        else:
            lines.append(re.sub(r"https?://\S+", "[URL]", line))
    cause = " ".join(lines)[:500] or "no diagnostic was returned"
    return _NativeCommandFailure(f"{operation} failed: {source} (exit {result.returncode}): {cause}")


def _git(repo: Path, *args: str, environment: Mapping[str, str] | None = None) -> str:
    env = execution_environment(_environment(environment), repo)
    git = execution_executable("git", env, repo)
    return subprocess.run(
        [git, "-C", str(repo), *args], capture_output=True, text=True, check=True,
        timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env,
    ).stdout.strip()


def _unpack(content: bytes, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
        for member in archive.getmembers():
            relative = PurePosixPath(member.name)
            if relative.is_absolute() or ".." in relative.parts or not member.isfile():
                raise ValueError("Unsafe reflected payload member")
            path = destination.joinpath(*relative.parts)
            path.resolve().relative_to(destination.resolve())
            content = cast(BinaryIO, archive.extractfile(member)).read()
            if path.exists() and path.read_bytes() == content:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            pending = path.with_name(f".{path.name}.{uuid.uuid4().hex}.pending")
            try:
                pending.write_bytes(content)
                pending.chmod(member.mode & 0o777)
                os.replace(pending, path)
            finally:
                pending.unlink(missing_ok=True)


def _installed_metadata(
    home: Path, source: str, *, required: bool = True, cache_root: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    name, marketplace = identity(source)
    if cache_root is None:
        cache_root = home / "cache"
        cache_root.resolve().relative_to(home.resolve())
    if cache_root.is_symlink() or (cache_root.exists() and getattr(cache_root.lstat(), "st_reparse_tag", False)):
        raise ValueError("Linked native cache root is not operation-owned")
    cache = cache_root / "marketplaces"
    cache.resolve().relative_to(cache_root.resolve())
    if cache.is_symlink() or (cache.exists() and getattr(cache.lstat(), "st_reparse_tag", False)):
        raise ValueError("Linked native marketplace cache is not operation-owned")
    matches = []
    for root in sorted(cache.iterdir()) if cache.exists() else ():
        if not root.is_dir():
            continue
        if root.is_symlink() or getattr(root.lstat(), "st_reparse_tag", False):
            raise ValueError("Linked native marketplace clone is not operation-owned")
        root.resolve(strict=True).relative_to(cache.resolve())
        path = marketplace_manifest_path(root)
        if path is None:
            continue
        member = path
        while member != root:
            if member.is_symlink() or getattr(member.lstat(), "st_reparse_tag", False):
                raise ValueError("Linked native marketplace manifest is not operation-owned")
            member = member.parent
        path.resolve(strict=True).relative_to(root.resolve())
        catalog = strict_json(path)
        if catalog.get("name") == marketplace and any(
            isinstance(item, dict) and item.get("name") == name for item in catalog.get("plugins", [])
        ):
            matches.append(publication_metadata(root, source))
    if not matches and not required:
        return None
    if len(matches) != 1:
        raise ValueError(f"Installed marketplace catalog is missing or ambiguous: {source}")
    metadata, entry = matches[0]
    if not metadata.get("owner"):
        raise ValueError(f"Marketplace owner metadata is missing: {marketplace}")
    return metadata, entry


def _install(source: str, definition: dict[str, Any], home: Path, repo: Path,
             copilot_command: tuple[str, ...], *, environment: Mapping[str, str] | None = None,
             execution_cwd: Path | None = None,
             check_cancelled: Callable[[], None] = lambda: None,
             runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
             authentication: Callable[[dict[str, Any], Mapping[str, str], Path], dict[str, str]] | None = None,
             cache_root: Path | None = None,
             native_cache: Callable[[], contextlib.AbstractContextManager[tuple[Path, bool, Callable[[], None]]]] | None = None,
             ) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    check_cancelled()
    name, marketplace = identity(source)
    payload = home / "installed-plugins" / marketplace / name
    payload.resolve().relative_to(home.resolve())
    # Native cwd normalization needs room for a trailing separator and NUL.
    if os.name == "nt" and len(str(payload.resolve()).encode("utf-16-le")) // 2 >= 259:
        raise ValueError(
            f"Windows venue payload working directory is too long: {source}; "
            "use a shorter repository/worktree path and retry preparation"
        )
    home.mkdir(parents=True, exist_ok=True)
    receipt = home / ".installation-complete.json"
    previous = strict_json(receipt)
    if previous and previous.get("source") != source:
        raise ValueError(f"Installation receipt source differs from requested source: {source}")
    settings_path = home / "settings.json"
    settings = _settings_document(settings_path)
    registrations = settings.get("extraKnownMarketplaces", {})
    registered = registrations.get(marketplace)
    if marketplace in registrations and registered != definition:
        raise ValueError(f"Registered marketplace origin differs from requested origin: {marketplace}")
    try:
        manifest = strict_json(payload / "plugin.json") or strict_json(
            payload / ".claude-plugin" / "plugin.json"
        )
    except json.JSONDecodeError:
        if previous:
            raise ValueError(f"Completed installation has an invalid payload manifest: {source}") from None
        manifest = {}
    if manifest.get("name") not in (None, name):
        raise ValueError(f"Installed payload identity differs from requested source: {source}")
    reusable = previous.get("source") == source and manifest.get("name") == name and registered == definition
    if reusable:
        metadata, entry = previous.get("catalog"), previous.get("entry")
        if (
            isinstance(metadata, dict) and metadata.get("name") == marketplace and metadata.get("owner")
            and isinstance(entry, dict) and entry.get("name") == name
        ):
            catalog_metadata(source, manifest, metadata, entry)
            return payload, metadata, entry
        publication = _installed_metadata(home, source, required=False)
        if publication is not None:
            metadata, entry = publication
            catalog_metadata(source, manifest, metadata, entry)
            if _settings_document(settings_path).get("extraKnownMarketplaces", {}).get(marketplace) != definition:
                raise ValueError(f"Registered marketplace origin changed during metadata hydration: {marketplace}")
            check_cancelled()
            atomic_json(receipt, {"source": source, "catalog": metadata, "entry": entry})
            return payload, metadata, entry
    origin = definition.get("source", {})
    location = origin.get("repo") if origin.get("source") == "github" else origin.get("url")
    if not isinstance(location, str) or not location:
        raise ValueError(f"Unsupported remote marketplace installation source: {marketplace}")
    if previous:
        check_cancelled()
        receipt.unlink()
    if registered is None:
        settings.setdefault("extraKnownMarketplaces", {})[marketplace] = definition
        check_cancelled()
        atomic_json(settings_path, settings)
    with _installation_workspace(retain_failed=runner is not None) as neutral, contextlib.ExitStack() as native_scope:
        if Path(neutral).resolve().is_relative_to(repo.resolve()):
            raise ValueError("Native installation commands require a neutral cwd outside the target checkout")
        if cache_root is None:
            cache_root = Path(neutral) / "cache"
        env = {
            **_environment(environment), "COPILOT_HOME": str(home),
            "COPILOT_CACHE_HOME": str(cache_root), "COPILOT_AUTO_UPDATE": "false",
        }
        env = (authentication or plugin_management_environment)(definition, env, execution_cwd or repo)
        if not copilot_command:
            raise ValueError("Native installation requires an executable")
        command_prefix = list(copilot_command)
        if copilot_command == ("copilot",):
            command_prefix[0] = env.get("COPILOT_PATH") or "copilot"
        command_prefix[0] = execution_executable(
            command_prefix[0], env, execution_cwd or repo,
        )
        if os.name == "nt" and command_prefix[0].lower().endswith((".cmd", ".bat")):
            command_prefix = windows_batch_command(command_prefix, env)
            command_prefix[0] = execution_executable(command_prefix[0], env, execution_cwd or repo)
        def command(arguments: list[str], operation: str) -> None:
            check_cancelled()
            try:
                result = (runner or subprocess.run)(
                    [*command_prefix, *arguments], cwd=neutral, env=env,
                    capture_output=True, text=True, timeout=240,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired as error:
                if isinstance(error.output, (str, bytes)):
                    error.output = redact_plugin_credentials(error.output, env)
                if isinstance(error.stderr, (str, bytes)):
                    error.stderr = redact_plugin_credentials(error.stderr, env)
                raise
            if result.returncode:
                raise _failure(operation, source, result, environment=env)
            check_cancelled()

        # Credentials and the executable are resolved above, so their failures never touch the
        # shared cache; it is entered only when a native command is about to run.
        refresh_cache = False
        invalidate: Callable[[], None] | None = None
        if native_cache is not None:
            cache_root, refresh_cache, invalidate = native_scope.enter_context(native_cache())
            env = {**env, "COPILOT_CACHE_HOME": str(cache_root)}
        if refresh_cache or (reusable and _installed_metadata(home, source, required=False) is None):
            command(["plugin", "marketplace", "update", marketplace], "Required marketplace refresh")
        if not reusable:
            command(["plugin", "install", source], "Required plugin installation")
        try:
            metadata, entry = cast(
                tuple[dict[str, Any], dict[str, Any]],
                _installed_metadata(home, source, cache_root=cache_root),
            )
        except ValueError:
            # The shared cache holds an ambiguous, linked or unreadable catalog although the
            # native commands succeeded: no later preparation may reuse it.
            if invalidate is not None:
                invalidate()
            raise
    if _settings_document(settings_path).get("extraKnownMarketplaces", {}).get(marketplace) != definition:
        raise ValueError(f"Registered marketplace origin changed during installation: {marketplace}")
    manifest = strict_json(payload / "plugin.json") or strict_json(
        payload / ".claude-plugin" / "plugin.json"
    )
    if manifest.get("name") != name:
        raise RuntimeError(f"Installer did not produce the requested payload: {source}")
    catalog_metadata(source, manifest, metadata, entry)
    check_cancelled()
    atomic_json(receipt, {"source": source, "catalog": metadata, "entry": entry})
    return payload, metadata, entry


def prepare_payload(
    source: str, definition: dict[str, Any], *, staging: Path, repo: Path,
    copilot_command: tuple[str, ...], environment: Mapping[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    check_cancelled: Callable[[], None],
    authentication: Callable[[dict[str, Any], Mapping[str, str], Path], dict[str, str]] | None = None,
) -> Path:
    """Acquire one source-qualified payload without repository registration."""
    home = _installation_home(staging, source, definition)
    with checkout_lock(home):
        payload, _, _ = _install(
            source, definition, home, repo, copilot_command,
            environment=environment, runner=runner, check_cancelled=check_cancelled,
            authentication=authentication,
        )
    return payload


def _is_external_path(candidate: Path, configured_root: Path | None) -> bool:
    if configured_root is None:
        return False
    try:
        return not candidate.resolve(strict=False).is_relative_to(configured_root.resolve(strict=False))
    except OSError:
        return False


def _item_has_external_origin(
    item: dict[str, Any],
    configured_root: Path | None,
) -> bool:
    """True when a request item carries an authored local origin outside the promoted footprint."""
    if configured_root is None:
        return False
    if "inventory" in item or "marketplace" in item:
        return False
    ref = item.get("reference")
    local_src = item.get("local_source")
    raw_root = (
        ref.get("marketplace_root")
        if isinstance(ref, dict)
        else (local_src.get("marketplace_root") if isinstance(local_src, dict) else None)
    )
    return (
        isinstance(raw_root, str)
        and bool(raw_root)
        and _is_external_path(Path(raw_root), configured_root)
    )


def _apply_promoted_marketplace_override(
    repo: Path,
    native_settings: RepoPluginSettings,
    request_plugins: list[dict[str, Any]],
    request_marketplaces: dict[str, Any],
    environment: dict[str, str],
) -> tuple[
    RepoPluginSettings,
    dict[str, Any],
    dict[str, tuple[dict[str, Any] | None, dict[str, Any]]],
    dict[str, Path],
]:
    """Redirect ``copilot-extensions`` declarations to the active promoted generation.

    Evaluates explicit external-checkout exemptions (from the checkout or from a
    controller's related-plugin request) against the configured footprint root BEFORE
    validating the active generation, so a broken active generation never aborts an
    explicitly configured external checkout. Returns ``(native, req_marketplaces,
    promoted_origins, promoted_roots)`` where ``promoted_origins`` pairs each
    overridden marketplace's initial authored origin with its promoted definition for
    fresh-origin verification under ``register_prepared()``'s lock.
    """
    promoted_request_items = [
        item for item in request_plugins
        if identity(item["source"])[1] == PROMOTED_MARKETPLACE_NAME
    ]
    target_uses_promoted = any(
        identity(source)[1] == PROMOTED_MARKETPLACE_NAME
        for source in native_settings.enabled_sources()
    )
    if not promoted_request_items and not target_uses_promoted:
        return native_settings, request_marketplaces, {}, {}
    configured_root = configured_promoted_footprint_root(env=environment)
    # 1. Check checkout-native external exemption BEFORE validating active generation.
    existing_local = local_marketplace_path(
        PROMOTED_MARKETPLACE_NAME, native_settings, repo_dir=repo,
    )
    if existing_local is not None and _is_external_path(existing_local, configured_root):
        return native_settings, request_marketplaces, {}, {}
    # 2. When the checkout does not enable @copilot-extensions plugins itself and its
    #    authored origin is absent or remote, preserve controller-supplied external
    #    local checkouts without validating the active promoted generation.
    authored_origin = native_settings.marketplaces.get(PROMOTED_MARKETPLACE_NAME)
    authored_is_remote_or_none = (
        authored_origin is None
        or authored_origin.get("source", {}).get("source") in REMOTE_MARKETPLACE_SOURCE_KINDS
    )
    if (
        not target_uses_promoted
        and authored_is_remote_or_none
        and promoted_request_items
        and all(
            item["source"] not in native_settings.enabled
            and _item_has_external_origin(item, configured_root)
            for item in promoted_request_items
        )
    ):
        return native_settings, request_marketplaces, {}, {}
    override = resolve_promoted_marketplace_override(env=environment)
    if override is None:
        return native_settings, request_marketplaces, {}, {}
    mp = load_marketplace(override.marketplace_dir)
    if mp is None or mp.name != PROMOTED_MARKETPLACE_NAME:
        raise PromotedOverrideError(
            f"Promoted marketplace at {override.marketplace_dir} does not declare "
            f"marketplace name {PROMOTED_MARKETPLACE_NAME!r}"
        )
    if existing_local is not None and _is_external_path(existing_local, override.footprint_root):
        return native_settings, request_marketplaces, {}, {}
    initial_origin = native_settings.marketplaces.get(PROMOTED_MARKETPLACE_NAME)
    definition = override.marketplace_definition()
    updated_native = RepoPluginSettings(
        enabled=dict(native_settings.enabled),
        marketplaces={**native_settings.marketplaces, PROMOTED_MARKETPLACE_NAME: definition},
    )
    updated_request_marketplaces = {
        **request_marketplaces, PROMOTED_MARKETPLACE_NAME: definition,
    }
    return (
        updated_native,
        updated_request_marketplaces,
        {PROMOTED_MARKETPLACE_NAME: (initial_origin, definition)},
        {PROMOTED_MARKETPLACE_NAME: override.footprint_root},
    )


def prepare(
    request: dict[str, Any], *, copilot_command: tuple[str, ...] = ("copilot",),
    diagnostics: list[dict[str, Any]] | None = None,
    environment: dict[str, str] | None = None,
    check_cancelled: Callable[[], None] = lambda: None,
    prepared_context: dict[str, Any] | None = None,
) -> dict[str, str]:
    check_cancelled()
    local_mode = request.get("local_mode", "copy")
    if local_mode not in {"copy", "reference"}:
        raise ValueError("Unknown local payload preparation mode")
    repo = Path(request["repo"]).resolve(strict=True)
    if request.get("worktree_id"):
        raise ValueError("Provider must resolve the explicit execution checkout before preparation")
    if not repo.is_dir():
        raise ValueError("Target checkout is not a directory")
    execution_cwd = repo
    environment = execution_environment(_environment(environment), execution_cwd)
    repo = Path(_git(repo, "rev-parse", "--show-toplevel", environment=environment)).resolve(strict=True)
    git_dir = Path(_git(repo, "rev-parse", "--absolute-git-dir", environment=environment)).resolve(strict=True)
    state_dir = git_dir / "copilot-venue-plugins"
    state_dir.resolve().relative_to(git_dir)
    staging = state_dir / "marketplaces"
    with checkout_lock(state_dir):
        ownership = strict_json(state_dir / "ownership.json")
        native_settings = _operator_settings(repo, ownership)
    authored_settings = native_settings
    request_marketplaces = dict(request.get("marketplaces", {}))
    promoted_origins: dict[str, tuple[dict[str, Any] | None, dict[str, Any]]] = {}
    promoted_roots: dict[str, Path] = {}
    if local_mode == "reference":
        (
            native_settings,
            request_marketplaces,
            promoted_origins,
            promoted_roots,
        ) = _apply_promoted_marketplace_override(
            repo, native_settings, request["plugins"], request_marketplaces, environment,
        )
    inventory = inventory_paths(repo, environment) if local_mode == "reference" else None
    host_sources = {item["source"] for item in request["plugins"]}
    marketplaces = {**request_marketplaces, **native_settings.marketplaces}
    host_selection = []
    omitted = set()
    for item in request["plugins"]:
        spec = selection_spec(item)
        _name, marketplace = identity(item["source"])
        authored_origin = authored_settings.marketplaces.get(marketplace)
        origin = native_settings.marketplaces.get(marketplace)
        selected = None
        if "target_relative" in item and native_settings.enabled.get(item["source"]) is False:
            continue
        promoted_external_controller = (
            marketplace in promoted_origins
            and (
                authored_origin is None
                or authored_origin.get("source", {}).get("source") in REMOTE_MARKETPLACE_SOURCE_KINDS
            )
            and _item_has_external_origin(item, promoted_roots.get(marketplace))
        )
        if origin is not None and not (
            item["source"] not in native_settings.enabled
            and (
                (
                    item.get("local_source")
                    and origin.get("source", {}).get("source") in REMOTE_MARKETPLACE_SOURCE_KINDS
                )
                or promoted_external_controller
            )
        ):
            kind = origin.get("source", {}).get("source")
            if kind not in REMOTE_MARKETPLACE_SOURCE_KINDS | LOCAL_MARKETPLACE_SOURCE_KINDS:
                raise ValueError(f"Unsupported target marketplace source: {marketplace}")
            required = (
                native_settings.enabled.get(item["source"], False) if local_mode == "reference"
                else item["source"] in native_settings.enabled
            ) or bool(item.get("resolve_on_target")) or marketplace in promoted_origins
            selected = _plan_item(
                item, (repo, native_settings), marketplaces,
                allow_external=True, existing_root=staging,
                required=required and not spec.get("allow_missing", False),
                local_mode="reference" if kind in LOCAL_MARKETPLACE_SOURCE_KINDS else local_mode,
            )
            if selected is None and spec.get("allow_missing") and kind in LOCAL_MARKETPLACE_SOURCE_KINDS:
                omitted.add(item["source"])
                continue
            if selected is not None and kind in LOCAL_MARKETPLACE_SOURCE_KINDS:
                selected["native_local"] = True
        if selected is None and "target_relative" in item:
            item = bind_target(item, repo, request.get("target_repository"), environment)
        host_selection.append(selected if selected is not None else item)
    native_selection = []
    for source in native_settings.enabled_sources():
        if source in host_sources:
            continue
        _name, marketplace = identity(source)
        owner_settings = native_settings
        declarations = marketplaces
        if (
            marketplace not in native_settings.marketplaces
            and not (local_mode == "reference" and source in ownership.get("inventorySources", {}))
        ):
            projected = _settings_document(
                repo / ".github" / "copilot" / "settings.local.json"
            ).get("extraKnownMarketplaces", {}).get(marketplace)
            owned = ownership.get("extraKnownMarketplaces", {})
            if marketplace in owned and projected == owned[marketplace]:
                cache_root = Path(projected["source"]["path"]).resolve(strict=True)
                if ownership.get("referenceMarketplaces", {}).get(marketplace) != projected:
                    cache_root.relative_to(staging.resolve())
                owner_settings = RepoPluginSettings(marketplaces={marketplace: projected})
                declarations = {**marketplaces, marketplace: projected}
        native_selection.append(cast(dict[str, Any], _plan_item(
            {"source": source, "enable": True}, (repo, owner_settings), declarations,
            allow_external=True, existing_root=staging,
            local_mode="reference" if marketplace in native_settings.marketplaces
            and native_settings.marketplaces[marketplace].get("source", {}).get("source")
            in LOCAL_MARKETPLACE_SOURCE_KINDS else local_mode,
        )))
        if native_selection[-1].get("reference") is not None:
            native_selection[-1]["native_local"] = True
    selection = [*host_selection, *native_selection]
    if selection:
        occupied: dict[str, Path | str] = {}
        for item in selection:
            _name, marketplace = identity(item["source"])
            native_root = local_marketplace_path(marketplace, native_settings, repo_dir=repo)
            if native_root is not None:
                occupied[marketplace] = native_root.resolve()
            elif marketplace in native_settings.marketplaces:
                occupied[marketplace] = json.dumps(native_settings.marketplaces[marketplace], sort_keys=True)
            elif item.get("native_local") and item.get("reference"):
                occupied.setdefault(marketplace, Path(item["reference"]["marketplace_root"]).resolve())
        projected = []
        for item in selection:
            reference = item.get("reference")
            local_source = item.get("local_source")
            if (reference is None and local_source is None) or "local_path" in item:
                projected.append(item)
                continue
            logical = item["source"]
            name, marketplace = identity(logical)
            root = Path(
                reference["marketplace_root"] if reference
                else cast(dict[str, Any], local_source)["marketplace_root"],
            ).resolve()
            previous_root = occupied.setdefault(marketplace, root)
            if root != previous_root:
                digest = hashlib.sha256(f"{marketplace}\0{root}".encode()).hexdigest()[:16]
                alias = f"{marketplace[:40]}-venue-{digest}"
                source = f"{name}@{alias}"
                previous_alias = ownership.get("pluginIdentities", {}).get(logical)
                if (
                    alias in native_settings.marketplaces
                    and previous_alias != source
                ):
                    raise ValueError(f"Reference marketplace alias collides with an authored registration: {alias}")
                if alias in native_settings.marketplaces:
                    item = cast(dict[str, Any], _plan_item(
                        {"source": source, "enable": item["enable"]}, (repo, native_settings),
                        native_settings.marketplaces, allow_external=True, local_mode="reference",
                    ))
                    item["native_local"] = True
                elif reference is not None:
                    definition = reference["definition"]
                    item = {
                        **item, "source": source,
                        "reference": {
                            **reference,
                            "definition": {
                                **definition, "source": {
                                    **definition["source"],
                                    "manifestName": item["catalog"]["name"],
                                },
                            },
                        },
                    }
                else:
                    item = {**item, "source": source}
                item["logical_source"] = logical
                if native_settings.enabled.get(logical) is False:
                    item["enable"] = False
            projected.append(item)
        selection = projected
    payloads = {}
    roots = {}
    enabled = {}
    publications = {}
    # One native cache per marketplace origin, persisted in the repository's common Git
    # directory: a fresh cache re-clones the whole marketplace, which dominates install
    # time, so every worktree's preparation reuses (and refreshes) the verified one.
    native_caches = contextlib.ExitStack()
    common_git_dir = Path(_git(repo, "rev-parse", "--git-common-dir", environment=environment))
    if not common_git_dir.is_absolute():
        common_git_dir = repo / common_git_dir
    cache_outcomes: list[dict[str, Any]] = []
    caches = _NativeCaches(
        native_caches, common_git_dir.resolve(strict=True) / "copilot-venue-native-cache",
        environment, cache_outcomes,
    )

    with native_caches:
        for item in selection:
            check_cancelled()
            source = item["source"]
            if source in payloads:
                continue
            _name, marketplace = identity(source)
            if inventory is not None and "marketplace" in item:
                available = inventory_item(
                    source, *inventory, definition=item["marketplace"],
                    environment=environment, execution_cwd=execution_cwd,
                )
                if available is not None:
                    item = {**item, **available}
            if item.get("resolve_on_target"):
                if marketplace not in native_settings.marketplaces:
                    if inventory is None:
                        raise ValueError(f"Required target marketplace is undeclared: {marketplace}")
                    item = {**item, **installed_item(source, *inventory)}
                    item.pop("resolve_on_target")
                else:
                    item = cast(dict[str, Any], _plan_item(
                        item, (repo, native_settings), native_settings.marketplaces,
                        allow_external=True, existing_root=staging,
                        local_mode=local_mode,
                    ))
                if item.get("resolve_on_target"):
                    raise ValueError(f"Required target plugin could not be resolved: {source}")
            if "inventory" in item:
                payloads[source] = item["inventory"]["payload"]
                enabled[source] = item["enable"]
                publications[source] = item
                continue
            reference = item.get("reference")
            if reference is not None:
                if local_mode != "reference" and not item.get("target_owned") and not item.get("native_local"):
                    raise ValueError("Filesystem references require explicit reference mode")
                payload = Path(reference["payload"]).resolve(strict=True)
                root = Path(reference["marketplace_root"]).resolve(strict=True)
                payload.relative_to(root)
                roots[marketplace] = str(root)
                payloads[source] = str(payload)
                enabled[source] = item["enable"]
                publications[source] = {
                    **item, "native_marketplace": native_settings.marketplaces.get(marketplace),
                }
                continue
            root = staging / marketplace
            root.resolve().relative_to(state_dir.resolve())
            roots[marketplace] = str(root)
            root.mkdir(parents=True, exist_ok=True)
            # Per-marketplace install/copy serialization does not hold the checkout
            # registration lock across a network fetch.
            with checkout_lock(root):
                if "local_path" in item:
                    payload = Path(item["local_path"]).resolve(strict=True)
                    payload.relative_to(root.resolve())
                elif "archive" in item:
                    content = base64.b64decode(item["archive"])
                    if hashlib.sha256(content).hexdigest() != item["digest"]:
                        raise ValueError("Reflected payload digest mismatch")
                    destination = root / "snapshots" / item["digest"]
                    destination.resolve().relative_to(root.resolve())
                    _unpack(content, destination)
                    payload = destination / item["relative"]
                else:
                    install_home = _installation_home(staging, source, item["marketplace"])
                    payload, item["catalog"], item["entry"] = _install(
                        source, item["marketplace"], install_home, repo,
                        copilot_command,
                        environment=environment, execution_cwd=execution_cwd,
                        check_cancelled=check_cancelled,
                        native_cache=functools.partial(caches.session, source, item["marketplace"]),
                    )
                payloads[source] = str(payload)
                enabled[source] = item["enable"]
                publications[source] = {
                    **item, "native_marketplace": native_settings.marketplaces.get(marketplace),
                }
            manifest = plugin_manifest(payload)
            item["requirements"] = dependencies(manifest, marketplace)
    # Generated settings are repository-local preferences, not product changes.
    check_cancelled()
    exclude = Path(_git(repo, "rev-parse", "--git-path", "info/exclude", environment=environment))
    if not exclude.is_absolute():
        exclude = repo / exclude
    common = Path(_git(repo, "rev-parse", "--git-common-dir", environment=environment))
    if not common.is_absolute():
        common = repo / common
    exclude.resolve().relative_to(common.resolve())
    with checkout_lock(exclude.parent):
        check_cancelled()
        ignored = "/.github/copilot/settings.local.json"
        previous = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if ignored not in previous.splitlines():
            with exclude.open("a", encoding="utf-8") as stream:
                stream.write(("\n" if previous and not previous.endswith("\n") else "") + ignored + "\n")
    # No settings publication until EVERY required install/copy completed.
    requirements: list[dict[str, Any]] = []
    result = register_prepared(
        repo, payloads, enabled, roots, state_dir=state_dir, publications=publications,
        diagnostics=requirements, initial_owned_plugins=ownership.get("enabledPlugins", {}),
        check_cancelled=check_cancelled,
        inventory=inventory,
        environment=environment,
        prepared_context=prepared_context,
        omitted_sources=omitted,
        promoted_origins=promoted_origins or None,
    )
    if prepared_context is not None and cache_outcomes:
        # Reaches the SSH caller through the compiled context; the engine's diagnostics
        # frame is replayed by the caller's report_diagnostic, which only knows companions.
        prepared_context["native_cache"] = cache_outcomes
    for source in sorted(omitted):
        diagnostic = {"source": source, "status": "missing-local-allowed"}
        if diagnostics is not None:
            diagnostics.append(diagnostic)
        report_diagnostic(diagnostic)
    if diagnostics is not None:
        diagnostics.extend(requirements)
    else:
        for item in requirements:
            report_diagnostic(item)
    return result
