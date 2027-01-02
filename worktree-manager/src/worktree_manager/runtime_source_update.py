"""Prepare one service-source portfolio for the exact suite engine being invoked."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import application_footprints
from . import engine_client as ec
from .runtime_application_update import MANAGER_SELF_UPDATE_BUDGET_S, _acquisition_root
from .runtime_source import ResolvedSource, SourceAcquisitionError, _git, acquire
from .runtime_source_config import RuntimeSource, configured_source
from .runtime_source_prepare import (
    _prepare_applications,
    _preparation_heartbeat,
    prepare_applications,
    prepare_footprint,
    prepare_local_applications,
    preparer as _preparer,
    resolve_leased_promoted_override,
)
from .self_install import default_root

_DEFAULT_PREPARE_APPLICATIONS = prepare_applications
_DEFAULT_PREPARE_FOOTPRINT = prepare_footprint

SCHEMA = "copilot-extensions.prepared-runtime-sources"
CONTRACT = 2
SUITE_PREPARATION_BASE_S = 1500.0
SUITE_PREPARATION_PER_APP_S = 360.0
SUITE_PREPARATION_FLOOR_S = SUITE_PREPARATION_BASE_S + SUITE_PREPARATION_PER_APP_S
SUITE_PREPARATION_MAX_S = 6000.0
SUITE_ENGINE_AND_CLOSEOUT_BUDGET_S = 4200.0
SUITE_RUNNER_TIMEOUT_S = (
    SUITE_PREPARATION_MAX_S
    + MANAGER_SELF_UPDATE_BUDGET_S
    + SUITE_ENGINE_AND_CLOSEOUT_BUDGET_S
)


class SuitePreparationError(ValueError):
    """Preparation failed after engine capability validation succeeded."""


def _preparation_budget_seconds(count: int) -> float:
    """Scale suite preparation budget (fixed overhead + per-app build) inside the 7200s cache-prune window."""
    return min(
        SUITE_PREPARATION_MAX_S,
        max(
            SUITE_PREPARATION_FLOOR_S,
            SUITE_PREPARATION_BASE_S + SUITE_PREPARATION_PER_APP_S * max(1, count),
        ),
    )


@dataclass(frozen=True)
class PreparedSuite:
    arguments: list[str]
    engine_command: list[str] | None = None
    promoted_footprint: Path | None = None
    payload_marketplace: Path | None = None
    all_runtimes_current: bool = False
    reused_bridge_slot: Path | None = None
    mirror_publication_deferred: bool = False
    verified_inventory: dict[str, Any] | None = None
    manager_already_current: bool = False
    manager_prepared_footprint: tuple[Path, str, str, float] | None = None
    manager_preparation_error: str | None = None
    _custody: ExitStack | None = field(default=None, repr=False, compare=False)

    def close(self) -> None:
        if self._custody is not None:
            self._custody.close()

    def __enter__(self) -> PreparedSuite:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _on_profile_new_footprint() -> bool:
    return (
        not os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
        and application_footprints.install_footprint() == "new"
    )


def effective_selection(selection: RuntimeSource) -> RuntimeSource | None:
    """Resolve the source selection for suite updates.

    On the legacy footprint (or for an explicitly selected
    ``COPILOT_EXTENSIONS_CONTEXT`` cell), ``marketplace`` delegates directly
    to the legacy installers. On the profile ``new`` application footprint,
    ``marketplace`` prepares application snapshots from ``RuntimeSource``'s
    independent ``main`` channel (never inheriting Manager's ``[source]`` fork
    or synthesizing ``allow_dev=True``) so ``agent-worktrees update``
    reconciles ``apps/<app>`` rather than falling back to legacy ``~/.<app>``
    roots.
    """
    if selection.channel != "marketplace":
        return selection
    if not _on_profile_new_footprint():
        return None
    return RuntimeSource("main", repo=selection.repo)


_effective_selection = effective_selection


@contextmanager
def _acquire_with_heartbeat(
    selection: RuntimeSource, **kwargs: Any,
) -> Iterator[ResolvedSource]:
    cm = acquire(selection, **kwargs)
    with _preparation_heartbeat("acquire-source"):
        resolved = cm.__enter__()
    try:
        yield resolved
    except BaseException as exc:
        if not cm.__exit__(type(exc), exc, exc.__traceback__):
            raise
    else:
        cm.__exit__(None, None, None)


@contextmanager
def repair_selection(arguments: list[str]) -> Iterator[ResolvedSource | None]:
    """Hold one service-source choice through engine repair and suite execution."""
    selection = effective_selection(configured_source())
    if arguments[:1] != ["--repair-engine"] or len(arguments) < 2 or selection is None:
        yield None
        return
    _source_options(arguments[2:])
    tool_path: Path | None
    try:
        tool_path = _preparer()
    except ValueError:
        tool_path = None
    deadline = time.monotonic() + SUITE_PREPARATION_FLOOR_S
    with resolve_leased_promoted_override(tool_path, deadline=deadline) as leased_override:
        if leased_override is not None:
            folder, metadata, _leased_target = leased_override
            if metadata.get("kind") == "local-promotion" and _on_profile_new_footprint():
                # Local-promotion footprints bypass Git acquisition on the new footprint;
                # yield None so _repair_installation() and prepare_suite() both consume it.
                yield None
                return
            if metadata.get("kind") == "promoted-checkout":
                selection = RuntimeSource("exact", repo=str(folder), ref=metadata["commit"])
    with _acquire_with_heartbeat(selection) as resolved:
        yield resolved


def _source_options(arguments: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--skip-modules", nargs="*")
    parser.add_argument("--runtime-sources")
    try:
        options, _unknown = parser.parse_known_args(arguments)
    except argparse.ArgumentError as error:
        raise ValueError(f"Invalid source-backed update arguments: {error}") from error
    if options.runtime_sources is not None:
        raise ValueError("Manager owns --runtime-sources; do not supply a second source packet")
    return options


def _targets(inventory: dict[str, Any], arguments: list[str]) -> list[str]:
    from . import footprint_migration_state
    from .installation_updates import _engine_rows

    capability = inventory.get("runtime_sources")
    if (
        not isinstance(capability, dict) or capability.get("schema") != SCHEMA
        or type(capability.get("version")) is not int or capability["version"] != CONTRACT
    ):
        raise ValueError(
            "Selected engine lacks prepared runtime source support. No update was run; "
            "update that engine through its existing marketplace/setup flow first."
        )
    on_new_footprint = _on_profile_new_footprint()
    if on_new_footprint and capability.get("application_footprint_targeting") != 1:
        raise ValueError(
            "Selected engine lacks application-footprint targeting support. No update was run; "
            "upgrade agent-worktrees to a footprint-aware version before updating applications."
        )
    options = _source_options(arguments)
    names = []
    for row in _engine_rows(inventory):
        name = row["id"]
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ValueError("Engine inventory contains an invalid runtime identifier")
        if row["kind"] == "none" or not row["updatable"]:
            continue
        if on_new_footprint and name in footprint_migration_state.SSH_CARRIERS:
            continue
        if row["kind"] not in {"universal", "machine-gated"}:
            raise ValueError(f"Engine inventory contains an unsupported runtime scope for {name}")
        if name != "agent-worktrees" and options.skip_modules is not None and (
            not options.skip_modules or name in options.skip_modules
        ):
            continue
        names.append(name)
    if "agent-worktrees" not in names:
        raise ValueError("Selected engine has no eligible engine runtime; repair its inventory first")
    return sorted(names)


def _application_profiles(
    inventory: dict[str, Any], names: list[str],
) -> dict[str, dict[str, Any] | None]:
    profiles = inventory["runtime_sources"].get("application_profiles")
    if not isinstance(profiles, dict):
        raise ValueError("Selected engine lacks owned application profile inventory; update its tooling")
    result: dict[str, dict[str, Any] | None] = {}
    for name in names:
        row = profiles.get(name)
        if row is None:
            if name == "agent-containers":
                raise ValueError("Containers application profile selection is unavailable")
            result[name] = None
            continue
        value = row.get("selection") if isinstance(row, dict) else None
        if (
            not isinstance(value, dict)
            or value.get("schema") != "copilot-extensions.runtime-application-profile"
            or type(value.get("version")) is not int or value["version"] != 1
            or value.get("plugin") != name
            or set(value) != {"schema", "version", "plugin", "runtime_root", "profile", "extras"}
            or not isinstance(value["runtime_root"], str) or not Path(value["runtime_root"]).is_absolute()
            or not isinstance(value["profile"], str)
            or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value["profile"]) is None
            or not isinstance(value.get("extras"), list)
            or len(value["extras"]) > 64
            or any(not isinstance(extra, str)
                   or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", extra) is None
                   for extra in value["extras"])
            or len(set(value["extras"])) != len(value["extras"])
        ):
            raise ValueError(f"Application profile for {name} is unavailable: {row}")
        result[name] = value
    return result


def _parse_root_declared_python_projects(text: str) -> frozenset[str]:
    """Parse any extra Python project names declared in a root ``pyproject.toml``."""
    from . import source_config

    try:
        data = source_config.tomllib.loads(text)
    except (UnicodeError, ValueError):
        return frozenset()
    if not isinstance(data, dict):
        return frozenset()
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return frozenset()
    settings = tool.get("copilot-extensions")
    if not isinstance(settings, dict):
        return frozenset()
    locations = settings.get("python-projects")
    if not isinstance(locations, dict):
        return frozenset()
    return frozenset(name for name in locations if isinstance(name, str))


def _root_declared_python_projects(checkout: Path) -> frozenset[str]:
    """Return any extra Python project names declared in the target root ``pyproject.toml``."""
    manifest = checkout / "pyproject.toml"
    if manifest.is_symlink() or not manifest.is_file():
        return frozenset()
    try:
        text = manifest.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return frozenset()
    return _parse_root_declared_python_projects(text)


def _manifest_declares_no_runtime(text: str) -> bool:
    """True when a parsed ``plugin.json`` declares no installable runtime scope."""
    try:
        data = json.loads(text)
    except (UnicodeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    scope = data.get("runtimeScope")
    return scope is None or scope == "none"


def _is_retired_plugin_runtime(
    plugins_root: Path,
    name: str,
    *,
    declared_python_projects: frozenset[str] = frozenset(),
) -> bool:
    """True when ``name`` exists in ``plugins_root`` as a payload-only plugin without a Python runtime."""
    if name == "agent-worktrees" or name in declared_python_projects:
        return False
    plugin_dir = plugins_root / name
    if plugin_dir.is_symlink() or not plugin_dir.is_dir():
        return False
    pyproject = plugin_dir / "pyproject.toml"
    if pyproject.exists() or pyproject.is_symlink():
        return False
    manifest = plugin_dir / "plugin.json"
    if manifest.is_symlink() or not manifest.is_file():
        return False
    try:
        text = manifest.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return _manifest_declares_no_runtime(text)


def _active_commit_targets(
    names: list[str],
    resolved: ResolvedSource,
    *,
    deadline: float,
    environment: dict[str, str] | None = None,
) -> list[str]:
    """Filter retired runtimes by reading the selected ``resolved.commit`` without moving checkout HEAD."""
    candidates = [name for name in names if name != "agent-worktrees"]
    if not candidates:
        return names
    query_paths = ["pyproject.toml"]
    for name in candidates:
        query_paths.append(f"plugins/{name}/plugin.json")
        query_paths.append(f"plugins/{name}/pyproject.toml")
    try:
        listing = _git(
            resolved.checkout, "ls-tree", resolved.commit, "--", *query_paths,
            deadline=deadline, environment=environment,
        )
    except SourceAcquisitionError:
        return names
    entries: dict[str, tuple[str, str]] = {}
    for line in listing.splitlines():
        if not line:
            continue
        meta, sep, rel_path = line.partition("\t")
        if not sep:
            continue
        parts = meta.split(" ")
        if len(parts) >= 2:
            entries[rel_path] = (parts[0], parts[1])
    declared: frozenset[str] = frozenset()
    root_entry = entries.get("pyproject.toml")
    if root_entry is not None and root_entry[1] == "blob" and root_entry[0] in {"100644", "100755"}:
        try:
            root_text = _git(
                resolved.checkout, "show", f"{resolved.commit}:pyproject.toml",
                deadline=deadline, environment=environment,
            )
        except SourceAcquisitionError:
            return names
        declared = _parse_root_declared_python_projects(root_text)
    active: list[str] = []
    for name in names:
        if name == "agent-worktrees" or name in declared:
            active.append(name)
            continue
        if f"plugins/{name}/pyproject.toml" in entries:
            active.append(name)
            continue
        manifest_entry = entries.get(f"plugins/{name}/plugin.json")
        if (
            manifest_entry is None
            or manifest_entry[1] != "blob"
            or manifest_entry[0] not in {"100644", "100755"}
        ):
            active.append(name)
            continue
        try:
            manifest_text = _git(
                resolved.checkout, "show", f"{resolved.commit}:plugins/{name}/plugin.json",
                deadline=deadline, environment=environment,
            )
        except SourceAcquisitionError:
            active.append(name)
            continue
        if not _manifest_declares_no_runtime(manifest_text):
            active.append(name)
    return active


def _active_source_targets(
    names: list[str],
    resolved: ResolvedSource,
    *,
    deadline: float,
    environment: dict[str, str] | None = None,
) -> list[str]:
    """Drop non-engine inventory entries whose Python runtime was retired in ``resolved.commit``."""
    git_dir = resolved.checkout / ".git"
    if git_dir.exists() and not git_dir.is_symlink():
        return _active_commit_targets(names, resolved, deadline=deadline, environment=environment)
    plugins_root = resolved.checkout / "plugins"
    if plugins_root.is_symlink() or not plugins_root.is_dir():
        return names
    declared = _root_declared_python_projects(resolved.checkout)
    return [
        name for name in names
        if not _is_retired_plugin_runtime(plugins_root, name, declared_python_projects=declared)
    ]


def _profiles_and_extras(
    inventory: dict[str, Any], names: list[str],
) -> tuple[dict[str, dict[str, Any] | None], dict[str, tuple[str, ...]]]:
    profiles = _application_profiles(inventory, names)
    extras_map = {
        name: tuple(profile["extras"])
        for name, profile in profiles.items()
        if profile is not None
    }
    return profiles, extras_map


def _active_local_promotion_targets(
    names: list[str], leased_target: Path, metadata: dict[str, Any],
) -> list[str]:
    """Drop non-engine inventory entries whose Python runtime was retired in a local-promotion footprint."""
    from . import promoted_footprint as _pf

    manifest = metadata.get("manifest")
    applications = manifest.get("applications") if isinstance(manifest, dict) else None
    available_apps = (
        frozenset(key for key in applications if isinstance(key, str))
        if isinstance(applications, dict) else frozenset()
    )
    try:
        marketplace_dir = _pf.promoted_marketplace_dir(leased_target, metadata)
    except _pf.PromotedFootprintError:
        marketplace_dir = None
    if marketplace_dir is None:
        return names
    plugins_root = marketplace_dir / "plugins"
    if plugins_root.is_symlink() or not plugins_root.is_dir():
        return names
    return [
        name for name in names
        if not _is_retired_plugin_runtime(
            plugins_root, name, declared_python_projects=available_apps,
        )
    ]


def _local_main_seed(
    leased_target: Path,
    snapshots: dict[str, Path],
    manifest: dict[str, Any],
    expected_commit: str,
) -> str:
    candidates = [*(snap / "install-source.json" for snap in snapshots.values()), leased_target / "install-source.json"]
    for candidate in candidates:
        try:
            if candidate.is_symlink() or not candidate.is_file():
                continue
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        main_head = data.get("main_head") if isinstance(data, dict) else None
        if isinstance(main_head, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", main_head):
            return main_head
    seed = manifest.get("main_seed")
    return seed if isinstance(seed, str) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", seed) else expected_commit


def _manager_matches_suite(root: Path, effective: RuntimeSource) -> bool:
    """True only when both Manager and the suite track the same floating ``main`` repository."""
    from . import runtime_application_update, self_install, source_config

    if effective.channel != "main" or bool(effective.ref):
        return False
    if not runtime_application_update.is_application(root):
        return False
    try:
        mgr_repo = source_config.absolute_local_source(self_install.manager_repo(root))
        suite_repo = source_config.absolute_local_source(effective.repo)
        mgr_ref = self_install.manager_ref(root)
    except (OSError, ValueError):
        return False
    return mgr_repo == suite_repo and mgr_ref == "main"


def prepare_suite(
    project: str | None, arguments: list[str], *, environment: dict[str, str] | None = None,
    runtime_source: ResolvedSource | None = None,
    include_manager: bool = False,
) -> PreparedSuite:
    """Default to marketplace; otherwise qualify and pin before either update stage."""
    selection = configured_source()
    effective = _effective_selection(selection)
    selected_footprint: Path | None = None
    if runtime_source is not None and runtime_source.selection != (effective or selection):
        from . import promoted_footprint as _pf

        override = _pf.resolve_promoted_footprint_override(env=environment)
        if (
            override is None
            or override[1].get("kind") != "promoted-checkout"
            or runtime_source.selection != RuntimeSource("exact", repo=str(override[0]), ref=override[1]["commit"])
        ):
            raise ValueError("Runtime source policy changed after engine repair selection")
        selected_footprint = override[0]
    if effective is None:
        from . import promoted_footprint as _pf

        tool_opt: Path | None
        try:
            tool_opt = _preparer()
        except ValueError:
            tool_opt = None
        selected_override = _pf.resolve_promoted_footprint_override_path(env=environment)
        if selected_override is None:
            return PreparedSuite(arguments)
        custody = ExitStack()
        try:
            leased = custody.enter_context(
                resolve_leased_promoted_override(
                    tool_opt, env=environment, deadline=time.monotonic() + SUITE_PREPARATION_FLOOR_S,
                )
            )
            if leased is None:
                custody.close()
                return PreparedSuite(arguments)
            return PreparedSuite(arguments, promoted_footprint=leased[0], _custody=custody.pop_all())
        except Exception:
            custody.close()
            raise
    from . import main_marketplace, promoted_footprint as _pf

    can_heal_mirror = (
        _on_profile_new_footprint()
        and selected_footprint is None
        and effective.channel == "main"
        and (environment or os.environ).get(_pf.OVERRIDE_DISABLE_ENV) != "1"
        and _pf.resolve_promoted_footprint_override_path(env=environment) is None
        and main_marketplace.needs_mirror_recovery(env=environment)
    )

    eff = effective
    healed_mirror = False
    recovered_source: ResolvedSource | None = None
    recovered_marketplace: Path | None = None
    recovered_lifecycle_deadline: float | None = None
    recovery_stack = ExitStack()
    manager_staging = ExitStack()
    try:
        def _heal_interrupted_mirror() -> bool:
            nonlocal healed_mirror, recovered_source, recovered_marketplace, recovered_lifecycle_deadline
            if not can_heal_mirror or healed_mirror:
                return False
            now_heal = time.monotonic()
            heal_deadline = now_heal + SUITE_PREPARATION_FLOOR_S
            heal_lifecycle_deadline = (
                now_heal + SUITE_PREPARATION_MAX_S + (MANAGER_SELF_UPDATE_BUDGET_S if include_manager else 0.0)
            )
            healed_source = (
                runtime_source
                if runtime_source is not None
                else recovery_stack.enter_context(
                    _acquire_with_heartbeat(eff, environment=environment, deadline=heal_lifecycle_deadline)
                )
            )
            with _preparation_heartbeat("sync-main-marketplace"):
                try:
                    recovered_marketplace = main_marketplace.sync_main_marketplace(
                        healed_source, deadline=heal_deadline,
                    )
                except main_marketplace.MirrorSyncDeferredError as exc:
                    print(
                        f"[worktree-manager] warning: main-marketplace mirror recovery deferred: {exc}",
                        file=sys.stderr,
                    )
                    return False
            recovered_source = healed_source
            recovered_lifecycle_deadline = heal_lifecycle_deadline
            healed_mirror = True
            return True

        def _resolve_engine_command() -> list[str] | None:
            cmd = ec.engine_base_command() if environment is None else ec.installed_engine_command(environment)
            return list(cmd) if cmd is not None else None

        def _read_inventory(cmd: list[str], env_override: dict[str, str] | None) -> dict[str, Any]:
            if env_override is None:
                return ec.run_json(project, ["update", "--inventory", "--json"], engine_command=cmd)
            return ec.run_json(
                project, ["update", "--inventory", "--json"],
                engine_command=cmd, environment=env_override,
            )

        command = _resolve_engine_command()
        if command is None:
            if _heal_interrupted_mirror():
                command = _resolve_engine_command()
            if command is None:
                raise ec.EngineError("the agent-worktrees engine is not installed", install_hint=True)

        inventory_env: dict[str, str] | None = environment
        if can_heal_mirror and not healed_mirror:
            base_env = dict(os.environ) if environment is None else dict(environment)
            base_env[_pf.OVERRIDE_DISABLE_ENV] = "1"
            inventory_env = base_env
        try:
            inventory = _read_inventory(command, inventory_env)
        except ec.EngineError as error:
            if _heal_interrupted_mirror():
                retry_command = _resolve_engine_command()
                if retry_command is None:
                    raise ec.EngineError("the agent-worktrees engine is not installed", install_hint=True) from error
                command = retry_command
                try:
                    inventory = _read_inventory(command, environment)
                except ec.EngineError as retry_error:
                    raise ec.EngineError(
                        "Cannot establish prepared runtime source support from the selected engine. "
                        "No update was run; repair or upgrade that engine through its existing "
                        f"marketplace/setup flow first. Provider diagnostic: {retry_error}",
                        install_hint=retry_error.install_hint,
                    ) from retry_error
            else:
                raise ec.EngineError(
                    "Cannot establish prepared runtime source support from the selected engine. "
                    "No update was run; repair or upgrade that engine through its existing "
                    f"marketplace/setup flow first. Provider diagnostic: {error}",
                    install_hint=error.install_hint,
                ) from error
        names = _targets(inventory, arguments)
        tool = _preparer()
        output = default_root().absolute() / "runtime-sources" / "applications" / uuid.uuid4().hex
        deadline = time.monotonic() + _preparation_budget_seconds(len(names))
        lifecycle_deadline = deadline + (MANAGER_SELF_UPDATE_BUDGET_S if include_manager else 0.0)
        if recovered_lifecycle_deadline is not None:
            lifecycle_deadline = min(lifecycle_deadline, recovered_lifecycle_deadline)
        if runtime_source is None and recovered_source is None:
            custody = ExitStack()
            try:
                leased_override = custody.enter_context(
                    resolve_leased_promoted_override(tool, env=environment, deadline=deadline)
                )
                if leased_override is not None:
                    folder, metadata, leased_target = leased_override
                    selected_footprint = folder
                    if metadata.get("kind") == "local-promotion":
                        manifest = metadata["manifest"]
                        expected_commit = manifest["source_commit"]
                        expected_tree = manifest["source_tree"]
                        prepared_names = _active_local_promotion_targets(names, leased_target, metadata)
                        profiles, prepared_extras = _profiles_and_extras(inventory, prepared_names)
                        try:
                            snapshots = prepare_local_applications(
                                tool,
                                leased_target,
                                tuple(prepared_names),
                                output,
                                commit=expected_commit,
                                deadline=deadline,
                                environment=environment,
                                extras=prepared_extras,
                            )
                        except ValueError as error:
                            raise SuitePreparationError(str(error)) from error
                        main_seed = _local_main_seed(leased_target, snapshots, manifest, expected_commit)
                        records = {
                            name: {"snapshot": str(snapshots[name]), "profile": profiles[name]}
                            for name in prepared_names
                        }
                        packet = json.dumps({
                            "schema": SCHEMA,
                            "version": CONTRACT,
                            "source": {"commit": expected_commit, "tree": expected_tree, "main_seed": main_seed},
                            "sources": records,
                        }, sort_keys=True)
                        return PreparedSuite(
                            [*arguments, "--runtime-sources", packet],
                            command,
                            promoted_footprint=selected_footprint,
                            verified_inventory=inventory,
                            _custody=custody.pop_all(),
                        )
                    effective = RuntimeSource("exact", repo=str(folder), ref=metadata["commit"])
                custody.close()
            except Exception:
                custody.close()
                raise
        payload_marketplace: Path | None = None
        mirror_deferred = False
        from ._unchanged_app_reuse import (
            _is_indirect,
            append_skip_modules,
            find_reusable_applications,
            installed_slot_if_reusable,
            parse_reuse_exclusions,
        )

        reuse_allowed, forced_components = parse_reuse_exclusions(arguments)
        reusable_apps: dict[str, str] = {}
        skip_unchanged: list[str] = []
        to_prepare: list[str] = []
        all_runtimes_current = False
        reused_bridge_slot: Path | None = None
        manager_already_current = False
        manager_prepared_footprint: tuple[Path, str, str, float] | None = None
        manager_preparation_error: str | None = None
        pinned_source = runtime_source if runtime_source is not None else recovered_source
        with (nullcontext(pinned_source) if pinned_source is not None else _acquire_with_heartbeat(
            effective, environment=environment, deadline=lifecycle_deadline,
        )) as resolved:
            prepared_names = _active_source_targets(
                names, resolved, deadline=deadline, environment=environment,
            )
            profiles, prepared_extras = _profiles_and_extras(inventory, prepared_names)
            wm_root = default_root().absolute()
            apps_parent = wm_root.parent
            effective_env = environment if environment is not None else os.environ
            if effective_env.get("COPILOT_EXTENSIONS_CONTEXT", "").strip():
                reuse_allowed = False
            env_wm_root = effective_env.get("WORKTREE_MANAGER_ROOT", "").strip()
            if env_wm_root:
                try:
                    env_path = Path(env_wm_root).expanduser()
                    canonical_root = (
                        Path.home() / ".copilot-extensions" / "apps" / "worktree-manager"
                    ).resolve()
                    if (
                        _is_indirect(env_path)
                        or env_path.resolve() != wm_root.resolve()
                        or env_path.resolve() != canonical_root
                    ):
                        reuse_allowed = False
                except OSError:
                    reuse_allowed = False
            if forced_components and not (forced_components <= set(prepared_names)):
                reuse_allowed = False
            if (
                reuse_allowed
                and _on_profile_new_footprint()
                and selected_footprint is None
                and apps_parent.name == "apps"
                and apps_parent.is_dir()
            ):
                reusable_apps = find_reusable_applications(
                    apps_parent,
                    prepared_names,
                    resolved=resolved,
                    extras=prepared_extras,
                    forced_components=forced_components,
                    deadline=deadline,
                    environment=environment,
                )
            if (
                _on_profile_new_footprint()
                and selected_footprint is None
                and effective.channel == "main"
                and (environment or os.environ).get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE") != "1"
            ):
                if (
                    recovered_marketplace is not None
                    and resolved is recovered_source
                    and main_marketplace.is_mirror_current(resolved)
                ):
                    payload_marketplace = recovered_marketplace
                else:
                    with _preparation_heartbeat("sync-main-marketplace"):
                        try:
                            payload_marketplace = main_marketplace.sync_main_marketplace(resolved, deadline=deadline)
                        except main_marketplace.MirrorSyncDeferredError as exc:
                            print(
                                f"[worktree-manager] warning: main-marketplace mirror update deferred: {exc}",
                                file=sys.stderr,
                            )
                            payload_marketplace = None
                            mirror_deferred = True
            all_runtimes_current = (
                payload_marketplace is not None
                and bool(prepared_names)
                and all(name in reusable_apps for name in prepared_names)
            )
            if "agent-bridge" in reusable_apps:
                reused_bridge_slot = apps_parent / "agent-bridge" / "versions" / reusable_apps["agent-bridge"]
            prepare_manager_in_suite = (
                include_manager
                and selected_footprint is None
                and _on_profile_new_footprint()
                and not effective_env.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
                and "--dry-run" not in arguments
                and _manager_matches_suite(wm_root.resolve(), effective)
            )
            using_shared_toolkit = (
                not all_runtimes_current
                and prepare_manager_in_suite
                and prepare_applications is _DEFAULT_PREPARE_APPLICATIONS
                and prepare_footprint is _DEFAULT_PREPARE_FOOTPRINT
            )
            shared_toolkit_cm: Any = nullcontext(tool)
            if not all_runtimes_current:
                skip_unchanged = [
                    name for name in prepared_names
                    if name != "agent-worktrees" and name in reusable_apps
                ]
                to_prepare = [name for name in prepared_names if name not in skip_unchanged]
                prepare_extras = {
                    name: prepared_extras[name]
                    for name in to_prepare
                    if name in prepared_extras
                }
                if using_shared_toolkit:
                    from .runtime_build_toolkit import application_builders, release_preparer

                    shared_toolkit_cm = release_preparer(
                        tool, resolved, output.parent, deadline=lifecycle_deadline,
                        owners=application_builders(tuple(to_prepare)),
                    )
            with shared_toolkit_cm as selected_tool:
                if not all_runtimes_current:
                    try:
                        prep_fn = _prepare_applications if using_shared_toolkit else prepare_applications
                        snapshots = prep_fn(
                            selected_tool, resolved, tuple(to_prepare), output, deadline=deadline,
                            environment=environment,
                            extras=prepare_extras,
                        )
                    except ValueError as error:
                        raise SuitePreparationError(str(error)) from error
                if prepare_manager_in_suite:
                    from . import self_install as _self_install

                    manager_deadline = min(
                        lifecycle_deadline - 30.0,
                        time.monotonic() + MANAGER_SELF_UPDATE_BUDGET_S,
                    )
                    wm_resolved_root = wm_root.resolve()
                    wm_previous = _self_install.current_version(wm_resolved_root)
                    try:
                        if wm_previous is not None and "--force" not in arguments:
                            wm_reusable = installed_slot_if_reusable(
                                wm_resolved_root, "worktree-manager",
                                resolved=resolved, deadline=manager_deadline, environment=environment,
                            )
                            if (
                                wm_reusable is not None
                                and wm_reusable == wm_previous
                                and not _self_install._binstubs_are_stale(
                                    application_slot=wm_resolved_root / "versions" / wm_reusable,
                                    root=wm_resolved_root,
                                )
                            ):
                                manager_already_current = True
                        if not manager_already_current:
                            if effective.channel == "main":
                                _pf.validate_promoted_commit(
                                    resolved.checkout, resolved.commit, deadline=manager_deadline,
                                )
                            apps_reuse = wm_resolved_root / "runtime-sources" / "applications"
                            reuse_root = apps_reuse if apps_reuse.is_dir() else None
                            fp_kwargs: dict[str, Any] = {
                                "deadline": manager_deadline,
                                "environment": environment,
                            }
                            if reuse_root is not None:
                                fp_kwargs["reuse_root"] = reuse_root
                            # Suite output lives inside the installation that Manager must replace.
                            stage = manager_staging.enter_context(
                                _acquisition_root(wm_resolved_root, disposable=True)
                            )
                            fp = prepare_footprint(
                                selected_tool, resolved, stage / "manager-footprint",
                                **fp_kwargs,
                            )
                            manager_prepared_footprint = (fp, resolved.commit, resolved.tree, manager_deadline)
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, TimeoutError) as error:
                        manager_preparation_error = f"Manager application update failed: {error}"
        recovery_stack.close()
        if all_runtimes_current:
            return PreparedSuite(
                list(arguments),
                command,
                promoted_footprint=selected_footprint,
                payload_marketplace=payload_marketplace,
                all_runtimes_current=True,
                reused_bridge_slot=reused_bridge_slot,
                mirror_publication_deferred=mirror_deferred,
                verified_inventory=inventory,
                manager_already_current=manager_already_current,
                manager_prepared_footprint=manager_prepared_footprint,
                manager_preparation_error=manager_preparation_error,
                _custody=manager_staging.pop_all() if manager_prepared_footprint else None,
            )
        forwarded_args = append_skip_modules(arguments, skip_unchanged)
        records = {name: {"snapshot": str(snapshots[name]), "profile": profiles[name]} for name in to_prepare}
        packet = json.dumps({
            "schema": SCHEMA, "version": CONTRACT,
            "source": {"commit": resolved.commit, "tree": resolved.tree, "main_seed": resolved.main_head},
            "sources": records,
        }, sort_keys=True)
        return PreparedSuite(
            [*forwarded_args, "--runtime-sources", packet],
            command,
            promoted_footprint=selected_footprint,
            payload_marketplace=payload_marketplace,
            reused_bridge_slot=reused_bridge_slot,
            mirror_publication_deferred=mirror_deferred,
            verified_inventory=inventory,
            manager_already_current=manager_already_current,
            manager_prepared_footprint=manager_prepared_footprint,
            manager_preparation_error=manager_preparation_error,
            _custody=manager_staging.pop_all() if manager_prepared_footprint else None,
        )
    finally:
        try:
            recovery_stack.close()
        finally:
            manager_staging.close()
