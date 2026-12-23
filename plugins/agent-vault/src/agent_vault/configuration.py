"""Portable vault/group selection; database and runtime custody stay native."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from collections.abc import Callable, Mapping
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .config import ResolvedVault

from configuration_context import context_from_owner, delivered_context, read_owner_context, ready_owner_prefix
from configuration_context.footprint import same_owner
from configuration_layers import Composition, ConfigurationError, Layer, compose, read_source

from . import _peer_launch as _peer_launch
from .invocation import CACHE_MAINTENANCE_FIELD, CACHE_TARGET_FIELDS

FIELDS = {"vault", "group", "enabled", CACHE_MAINTENANCE_FIELD, *CACHE_TARGET_FIELDS}

_ResolverSignature = tuple[tuple[str, int, int, int, int], ...]
_resolvers: dict[Path, tuple[_ResolverSignature, ModuleType]] = {}
_resolver_state_lock = threading.Lock()
_resolver_load_lock = threading.Lock()


def _reset_resolver_locks() -> None:
    global _resolver_state_lock, _resolver_load_lock
    _resolver_state_lock = threading.Lock()
    _resolver_load_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_resolver_locks)


def _resolver_signature(path: Path) -> _ResolverSignature:
    """Metadata-only fingerprint of the SDK source closure; reads no file bytes."""
    return tuple(
        (source.name, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
        for source in sorted(path.parent.glob("versioned_runtime*.py"))
        for info in (source.stat(),)
    )


def _retained_resolver(key: Path, signature: _ResolverSignature) -> ModuleType | None:
    with _resolver_state_lock:
        retained = _resolvers.get(key)
    if retained is not None and retained[0] == signature:
        return retained[1]
    return None


def _configuration_resolver(path: Path) -> ModuleType:
    """Reuse one loaded runtime SDK while its source closure is unchanged.

    Every load executes a fresh module that registers a process-lifetime
    at-fork callback, so loading it per resolution retains each copy for the
    life of the resident service. Warm hits stat the closure outside any
    lock; only a miss loads, once, behind the separate load lock.
    """
    key = path.absolute()
    current = _resolver_signature(path)
    resolver = _retained_resolver(key, current)
    if resolver is not None:
        return resolver
    with _resolver_load_lock:
        current = _resolver_signature(path)
        resolver = _retained_resolver(key, current)
        if resolver is not None:
            return resolver
        resolver = _peer_launch._load_primitive(path, "_vault_configuration_runtime")
        if _resolver_signature(path) == current:
            with _resolver_state_lock:
                _resolvers[key] = (current, resolver)
        return resolver


def service_configuration_root(cwd: str | None = None) -> str:
    """Qualify the native discovery directory before a resident changes cwd."""
    from configuration_context import RepositoryContextRequired

    from .config import (
        _discover_repo_config,
        _validate_config_data,
        configuration_selection,
        load_global_config,
    )
    from .repo_discovery import (
        eligible_discovered_repo,
        has_multi_repo_opt_in,
        has_native_selection,
    )

    selected, native_default = configuration_selection(cwd, strict=True)
    root = Path(selected or os.getcwd())
    if not root.is_absolute() or not root.is_dir():
        raise ConfigurationError("service configuration root must be an existing absolute directory")

    def _validated_machine() -> dict[str, Any]:
        machine = load_global_config(strict=True)
        _validate_config_data(machine, "global vault configuration", allow_native_only=True)
        return machine

    def _eligible_discovered(machine: Mapping[str, Any]) -> Path | None:
        found = eligible_discovered_repo(cwd, global_data=machine, strict=True)
        return found.path if found is not None else None

    try:
        report = owner_report(root, native_default=True) if native_default else owner_report(root)
    except RepositoryContextRequired:
        repo_path, _ = _discover_repo_config(cwd, strict=True)
        if repo_path is not None:
            raise
        machine = _validated_machine()
        discovered = _eligible_discovered(machine)
        if discovered is not None:
            try:
                discovered_report = owner_report(discovered)
            except RepositoryContextRequired:
                discovered_report = None
            if discovered_report is not None:
                context_from_owner(discovered_report)
        elif not (
            has_native_selection(machine)
            or machine.get("enabled") is True
            or ("enabled" not in machine and has_multi_repo_opt_in(cwd, global_data=machine, strict=True))
        ):
            raise
    else:
        if report is not None:
            context_from_owner(report)
        elif not native_default:
            machine = _validated_machine()
            discovered = _eligible_discovered(machine)
            if discovered is not None:
                try:
                    discovered_report = owner_report(discovered)
                except RepositoryContextRequired:
                    discovered_report = None
                if discovered_report is not None:
                    context_from_owner(discovered_report)
    root_text = str(root)
    if any(ord(character) < 32 for character in root_text):
        raise ConfigurationError("service configuration root contains control characters")
    return root_text


def resident_startup_context(cwd: str | None = None) -> ResolvedVault:
    """Resolve daemon startup context without guessing a vault on multi-repo hosts.

    Returns the normal resolved context when a single repository or explicit
    machine selection applies. When the resident starts outside a repository on
    a machine-enabled or multi-repo host without a default vault, returns a
    neutral empty context so the daemon can serve explicitly scoped client
    requests while unscoped credential calls continue to fail closed.
    """
    from configuration_context import RepositoryContextRequired

    from .config import (
        DEFAULT_TCP_PORT,
        ResolvedVault,
        _discover_repo_config,
        _validate_config_data,
        load_global_config,
        resolve_context,
    )
    from .repo_discovery import has_multi_repo_opt_in

    try:
        return resolve_context(cwd)
    except RepositoryContextRequired:
        repo_path, _ = _discover_repo_config(cwd, strict=True)
        if repo_path is not None:
            raise
        machine = load_global_config(strict=True)
        _validate_config_data(machine, "global vault configuration", allow_native_only=True)
        if machine.get("enabled") is True or (
            "enabled" not in machine and has_multi_repo_opt_in(cwd, global_data=machine, strict=True)
        ):
            return ResolvedVault(
                vault_name=None,
                kpdb=None,
                group=None,
                port=DEFAULT_TCP_PORT,
                sources=dict.fromkeys(("vault", "kpdb", "group", "port"), "default"),
            )
        raise


def service_configuration_snapshot(cwd: str | None = None) -> dict[str, str]:
    from .config import _global_config_path

    root = service_configuration_root(cwd)
    selected = _global_config_path()
    path = str(Path(root, selected).absolute())
    if any(ord(character) < 32 for character in path):
        raise ConfigurationError("service configuration path contains control characters")
    from .config import configuration_selection

    snapshot = {"root": root, "config": path}
    if configuration_selection(cwd, strict=True)[1]:
        snapshot["native_default_owner"] = "1"
    return snapshot


def _owner_peer(own_root: Path) -> Path | None:
    """The native Worktrees peer of a legacy or application-footprint vault root."""
    if own_root.resolve() == (Path.home() / ".agent-vault").resolve():
        return Path.home() / ".agent-worktrees"
    # The application footprint keeps sibling roots: <suite>/apps/<application>.
    if own_root.name == "agent-vault" and own_root.parent.name == "apps":
        return own_root.parent / "agent-worktrees"
    return None


_OwnerResolver = Callable[[Path], "str | os.PathLike[str] | None"]


def _owner_runtime_resolver(own_root: Path) -> _OwnerResolver | None:
    """The canonical completion-gated runtime resolver, when its SDK is retained."""
    # Installed wheels have no payload scripts; construction retains this SDK
    # beside the selected interpreter for read-only runtime resolution.
    slot = Path(sys.prefix)
    if slot.name == ".venv":
        slot = slot.parent
    path = slot / ".runtime-bootstrap" / "versioned_runtime.py"
    if not path.is_file() or path.is_symlink():
        path = Path(__file__).resolve().parents[1] / ".runtime-bootstrap" / "versioned_runtime.py"
    if not path.is_file() or path.is_symlink():
        path = own_root / "scripts" / "versioned_runtime.py"
    if not path.is_file():
        path = Path(__file__).resolve().parents[2] / "scripts" / "versioned_runtime.py"
    if not path.is_file():
        return None
    from configuration_context.readiness import qualify_resolver

    qualify_resolver(path, "agent-vault", "agent_vault")
    return cast(_OwnerResolver, _configuration_resolver(path).resolve_python)


def _legacy_report(root: Path) -> dict[str, object] | None:
    from .config import home_dir

    own_root = Path(os.environ.get("AGENT_RT_ROOT") or home_dir())
    peer = _owner_peer(own_root)
    if peer is None or not peer.is_dir():
        return None
    if (peer / ".installation-ownership.json").exists():
        raise _peer_launch.ContextRefused("legacy configuration owner has installation-cell ownership")
    resolve = _owner_runtime_resolver(own_root)
    environment = _peer_launch.legacy_peer_environment(dict(os.environ))
    environment.pop("AGENT_CONFIGURATION_CONTEXT", None)
    if resolve is not None:
        prefix = ready_owner_prefix(peer, "agent_worktrees", resolver=resolve)
    else:
        from agent_procutil.owned_process import run_caller_owned
        from configuration_context.runtime import deployed_runtime_python

        deployed = own_root / "bin" / (
            "resolve-runtime.ps1" if os.name == "nt" else "resolve-runtime.sh"
        )
        prefix = ready_owner_prefix(
            peer, "agent_worktrees",
            resolver=lambda selected: deployed_runtime_python(
                selected, resolver=deployed, environment=environment, runner=run_caller_owned,
            ),
        )
    if not prefix:
        return None
    return read_owner_context(
        prefix, root,
        environment=environment,
    )


def _checked_report(
    report: dict[str, object] | None, own: Mapping[str, str] | None,
) -> dict[str, object] | None:
    if report is not None and own is not None and (
        context_from_owner(report)["installation_cell"] != str(own["cellRoot"])
    ):
        raise ConfigurationError("Vault configuration belongs to another installation cell")
    return report


def owner_report(root: Path, *, native_default: bool = False) -> dict[str, object] | None:
    from .config import home_dir

    own_root = Path(os.environ.get("AGENT_RT_ROOT") or home_dir())
    raw = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "")
    if not raw and (
        own_root.name == "agent-vault" and own_root.parent.name == "plugins"
        and own_root.parent.parent.parent.name == "marketplaces"
    ):
        raw = str(own_root / "install.json")
    own = None
    if raw:
        own = _peer_launch.validate_owner(
            "agent-vault", own_root, raw,
        )
    report = delivered_context(repository_root=root)
    if report is None and native_default:
        return None
    if report is not None:
        _checked_report(report, own)
        if own is not None:
            return report
        fresh = _legacy_report(root)
        if fresh is None or not same_owner(context_from_owner(fresh), context_from_owner(report)):
            raise ConfigurationError("delivered configuration has no matching qualified owner")
        return fresh
    if own is None:
        return _legacy_report(root)
    peer = Path(own["cellRoot"]) / "plugins" / "agent-worktrees"
    try:
        peer.lstat()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise ConfigurationError("optional Worktrees installation could not be inspected") from error
    return _checked_report(read_owner_context(
        _peer_launch.launch_prefix("agent-vault", Path(own["pluginRoot"]), raw, "agent-worktrees"),
        root, environment=os.environ.copy(),
    ), own)


def _ordinary(raw: Mapping[str, object], directory: Path | None = None) -> dict[str, object]:
    from .config import _validate_config_data

    values = {key: value for key, value in raw.items() if key in FIELDS}
    _validate_config_data(values, "ordinary vault selection")
    if directory is not None and any(values.get(key) for key in CACHE_TARGET_FIELDS):
        from .cache_targets import preferences

        values.update(preferences(values, directory))
    return values


def compose_preferences(
    cwd: str | None, repo_data: Mapping[str, object],
    global_data: Mapping[str, object], ext_data: Mapping[str, object],
    *, repository_directory: Path | None = None, strict: bool = False,
) -> Composition | None:
    from .config import _global_config_path, configuration_selection

    selected, native_default = configuration_selection(cwd, strict=strict)
    root = Path(selected or os.getcwd()).resolve()
    report = owner_report(root, native_default=True) if native_default else owner_report(root)
    if report is None:
        return None
    context = context_from_owner(report)
    return explicit_preferences(root, context, report.get("repository_machine_root"), repo_data,
                                global_data, ext_data, repository_directory or root, _global_config_path().parent)


def explicit_preferences(
    root: Path, context: dict[str, Any], machine_root: object, repo_data: Mapping[str, object],
    global_data: Mapping[str, object], ext_data: Mapping[str, object],
    repository_directory: Path, machine_directory: Path,
) -> Composition:
    layers: list[Layer] = [{
        "id": "vault-defaults", "tier": "defaults", "origin": "defaults",
        "values": {
            "vault": None, "group": None, "enabled": False,
            "cache_entries": [], "cache_manifests": [],
        },
    }, {
        "id": "vault-native-extension", "tier": "repository", "origin": "base",
        "repository_id": context["repository_id"], "values": _ordinary(ext_data, root),
    }, {
        "id": "vault-selected-repository", "tier": "repository", "origin": "base",
        "repository_id": context["repository_id"],
        "values": _ordinary(repo_data, repository_directory or root),
    }]
    sources = [(context["base_root"], "repository", "base")]
    if context["binding"] == "bound":
        sources.append((context["knowledge_root"], "repository", "knowledge"))
    if isinstance(machine_root, str) and machine_root:
        sources.append((machine_root, "repository_machine", "repository_machine"))
    for root, tier, origin in sources:
        if not Path(root).exists():
            continue
        document = read_source(str(root), ".agent-vault.json")
        if document is None:
            continue
        raw = document["values"]
        if origin != "base" and set(raw) - FIELDS:
            raise ValueError("portable vault selection cannot change database or runtime custody")
        layer: Layer = {
            "id": f"vault-{origin}", "tier": tier, "origin": origin,
            "repository_id": context["repository_id"],
            "values": _ordinary(raw, Path(root)), "source": document["source"],
        }
        if tier == "repository_machine":
            layer["execution_machine"] = context["execution_machine"]
            layer["installation_cell"] = context["installation_cell"]
        layers.append(layer)
    machine = _ordinary(global_data, machine_directory)
    if "default_vault" in global_data:
        machine["vault"] = global_data["default_vault"]
    if "group" not in machine and "vault_group" in global_data:
        machine["group"] = global_data["vault_group"]
    layers.append({
        "id": "vault-native-machine-selection", "tier": "machine", "origin": "local_machine",
        "execution_machine": context["execution_machine"],
        "installation_cell": context["installation_cell"], "values": machine,
    })
    result = compose(context, layers)
    # Source references remain native selectors; composition never opens a vault.
    _ordinary(result["values"])
    return result


class ActivationUnresolved(ConfigurationError):
    """Activation could not resolve whether configuration opts the runtime in."""


def _owner_selection_pending() -> bool:
    """A Worktrees owner beside this vault has installed slots but no usable runtime.

    Applications activate concurrently, so on a footprint switch this vault can
    start before its configuration owner selects a slot; the owner then reads as
    absent and its opt-in would be silently ignored. Availability is decided by
    the same completion-gated resolver the owner report uses, so a completed
    ``last-known-good`` selection counts even without ``current-version``.
    """
    from .config import home_dir

    own_root = Path(os.environ.get("AGENT_RT_ROOT") or home_dir())
    peer = _owner_peer(own_root)
    if peer is None or not peer.is_dir():
        return False
    try:
        if not any((peer / "versions").iterdir()):
            return False
    except FileNotFoundError:
        return False
    except OSError:
        return True
    resolve = _owner_runtime_resolver(own_root)
    if resolve is None:
        return not any((peer / name).is_file() for name in ("current-version", "last-known-good"))
    try:
        return resolve(peer) is None
    except OSError:
        return True


def runtime_activation(
    cwd: str | None = None, *, owner_wait: float = 120.0,
    sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Whether startup must run: True opted in, False resolved and not opted in.

    Raises ``ActivationUnresolved`` when the owner or configuration cannot be
    resolved, so activation fails loudly instead of reporting "inactive".
    """
    from configuration_context import RepositoryContextRequired

    from .config import configuration_selection

    unresolved = (
        _peer_launch.ContextRefused, ConfigurationError, OSError, ValueError, RuntimeError,
    )
    try:
        # A native default owner is independent of Worktrees: never wait on it.
        if not configuration_selection(cwd, strict=True)[1]:
            deadline = clock() + owner_wait
            while _owner_selection_pending():
                if clock() >= deadline:
                    raise ActivationUnresolved(
                        "the Worktrees configuration owner is installed but selected no runtime"
                    )
                sleep(0.5)
        return runtime_enabled(cwd)
    except RepositoryContextRequired:
        # The owner resolved and no repository, discovered or machine source opts in.
        return False
    except ActivationUnresolved:
        raise
    except unresolved as error:
        # Malformed native sources raise RuntimeError; report them, never "inactive".
        raise ActivationUnresolved(str(error) or type(error).__name__) from error


def runtime_enabled(cwd: str | None = None) -> bool:
    """Resolve explicit runtime opt-in without loading extensions or a backend."""
    from .config import _discover_repo_config, _validate_config_data, load_global_config

    path, repository = _discover_repo_config(cwd, strict=True)
    machine = load_global_config(strict=True)
    _validate_config_data(repository, "repository vault configuration")
    _validate_config_data(machine, "global vault configuration", allow_native_only=True)
    from configuration_context import RepositoryContextRequired

    from .repo_discovery import eligible_discovered_repo, has_multi_repo_opt_in

    def _discovered_enabled() -> bool | None:
        if path is not None:
            return None
        discovered = eligible_discovered_repo(cwd, global_data=machine, strict=True)
        if discovered is None:
            return None
        try:
            composed = compose_preferences(
                str(discovered.path), discovered.values, machine, {},
                repository_directory=discovered.path, strict=True,
            )
        except RepositoryContextRequired:
            composed = None
        if composed is not None:
            return cast(bool, composed["values"]["enabled"])
        if "enabled" in machine:
            return cast(bool, machine["enabled"])
        return True

    try:
        result = compose_preferences(
            cwd, repository, machine, {},
            repository_directory=path.parent if path is not None else None, strict=True,
        )
    except RepositoryContextRequired:
        discovered_flag = _discovered_enabled()
        if discovered_flag is not None:
            return discovered_flag
        if "enabled" in machine:
            return cast(bool, machine["enabled"])
        if path is None and has_multi_repo_opt_in(cwd, global_data=machine, strict=True):
            return True
        if "enabled" in repository:
            return cast(bool, repository["enabled"])
        raise
    if result is not None:
        return cast(bool, result["values"]["enabled"])
    discovered_flag = _discovered_enabled()
    if discovered_flag is not None:
        return discovered_flag
    if "enabled" in machine:
        return cast(bool, machine["enabled"])
    if path is None and has_multi_repo_opt_in(cwd, global_data=machine, strict=True):
        return True
    if "enabled" in repository:
        return cast(bool, repository["enabled"])
    return False
