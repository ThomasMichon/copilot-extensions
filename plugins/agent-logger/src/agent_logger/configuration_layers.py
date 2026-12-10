"""Ordinary organization preferences through the existing Worktrees read owner."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from configuration_context import context_from_owner, delivered_context, read_owner_context
from configuration_context.footprint import (
    application_root, retained_runtime_sdk, same_owner, worktrees_runtime_root,
)
from configuration_layers import Layer, LayerOwner, compose

from . import _peer_launch as _peer_launch


def _legacy_owner_prefix() -> list[str]:
    from configuration_context import ready_owner_prefix

    from .repo_trust import _default_repos_yaml_root

    application = application_root("agent-logger", origin=__file__)
    bootstrap = retained_runtime_sdk()
    if bootstrap is not None:
        path = bootstrap
    elif application is not None:
        return []
    else:
        payload = Path(__file__).resolve().parents[2]
        manifest = payload / "plugin.json"
        if not manifest.is_file():
            return []
        if json.loads(manifest.read_text(encoding="utf-8")).get("name") != "agent-logger":
            raise ValueError("configuration SDK belongs to another payload")
        path = payload / "scripts" / "versioned_runtime.py"
        if not path.is_file() or path.is_symlink():
            return []
    from configuration_context.readiness import qualify_resolver

    qualify_resolver(path, "agent-logger", "agent_logger")
    sdk = _peer_launch._load_primitive(path, "_logger_configuration_versioned_runtime")
    runtime = (
        worktrees_runtime_root(application) if application is not None
        else _default_repos_yaml_root().absolute()
    )
    return ready_owner_prefix(runtime, "agent_worktrees", resolver=sdk.resolve_python)


def worktrees_owner_command(home: Path) -> tuple[list[str], dict[str, str] | None, dict[str, Any] | None]:
    """Select the existing optional native owner boundary without provisioning."""
    raw = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip()
    if not raw and (
        home.name == "agent-logger" and home.parent.name == "plugins"
        and home.parent.parent.parent.name == "marketplaces"
    ):
        raw = str(home / "install.json")
    own = _peer_launch.validate_owner("agent-logger", home, raw) if raw else None
    if own is not None:
        receipt = Path(own["cellRoot"]) / "plugins" / "agent-worktrees" / "install.json"
        prefix = _peer_launch.launch_prefix(
            "agent-logger", Path(own["pluginRoot"]), raw, "agent-worktrees",
        ) if receipt.exists() or receipt.is_symlink() else []
    else:
        prefix = _legacy_owner_prefix()
    environment = None
    if not raw:
        from .repo_trust import _default_repos_yaml_root

        environment = _peer_launch.legacy_peer_environment(dict(os.environ))
        if application_root("agent-logger", origin=__file__) is None:
            environment["AGENT_HOME"] = str(_default_repos_yaml_root().parent)
    return prefix, environment, own


def _owner_report(root: Path, home: Path) -> dict[str, Any] | None:
    prefix, environment, own = worktrees_owner_command(home)
    report = delivered_context(repository_root=root)
    if report is not None:
        reported_cell = context_from_owner(report)["installation_cell"]
        if own is not None and reported_cell != str(own["cellRoot"]):
            raise ValueError("configuration projection belongs to another installation cell")
    fresh = read_owner_context(prefix, root, required=report is not None, environment=environment)
    if fresh is not None:
        context = context_from_owner(fresh)
        if own is not None and context["installation_cell"] != str(own["cellRoot"]):
            raise ValueError("configuration owner belongs to another installation cell")
        if report is not None and not same_owner(context, context_from_owner(report)):
            raise ValueError("configuration projection differs from the current owner")
    return fresh


def _organization_file(root: Path) -> Path | None:
    from .config import REPO_CONFIG_FILENAMES
    from .repo_trust import has_symlink_ancestor

    for name in REPO_CONFIG_FILENAMES:
        path = root / name
        if path.is_file() and not path.is_symlink() and not has_symlink_ancestor(root, path):
            return path
    return None


def load_organization_layers(
    root: Path, base_path: Path | None, base_data: dict[str, Any],
    machine_data: dict[str, Any], home: Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, LayerOwner]]:
    from .config import DEFAULTS, _deep_merge, _load_repo_config
    from .repo_trust import repo_config_is_trusted

    report = _owner_report(root, home)
    if report is None:
        return _deep_merge(_deep_merge(DEFAULTS, base_data), machine_data), base_data, {}
    context = context_from_owner(report)
    context["base_root"] = str(root.absolute())
    repository_id = context["repository_id"]
    machine = context["execution_machine"]
    cell = context["installation_cell"]
    layers: list[Layer] = [{"id": "defaults", "tier": "defaults", "origin": "defaults", "values": DEFAULTS}]
    if base_path is not None:
        layers.append({
            "id": "repository", "tier": "repository", "origin": "base",
            "repository_id": repository_id, "installation_cell": cell, "values": base_data,
            "source": {"root": context["base_root"], "path": str(base_path.relative_to(root))},
        })
    repository_data = base_data
    if context["binding"] == "bound":
        knowledge = Path(context["knowledge_root"])
        if not repo_config_is_trusted(knowledge):
            raise ValueError("bound knowledge organization source is not trusted")
        path = _organization_file(knowledge)
        if path is not None:
            value = _load_repo_config(path)
            repository_data = _deep_merge(repository_data, value)
            layers.append({
                "id": "knowledge", "tier": "repository", "origin": "knowledge",
                "repository_id": repository_id, "installation_cell": cell, "values": value,
                "source": {"root": str(knowledge), "path": str(path.relative_to(knowledge))},
            })
    layers.append({
        "id": "machine", "tier": "machine", "origin": "local_machine",
        "execution_machine": machine, "installation_cell": cell, "values": machine_data,
        "source": {"root": str(home.absolute()), "path": "config.yaml"},
    })
    local = Path(report["repository_machine_root"])
    path = _organization_file(local)
    if path is not None:
        local_data = _load_repo_config(path)
        repository_data = _deep_merge(repository_data, local_data)
        layers.append({
            "id": "repository-machine", "tier": "repository_machine",
            "origin": "repository_machine", "repository_id": repository_id,
            "execution_machine": machine, "installation_cell": cell,
            "values": local_data,
            "source": {"root": str(local), "path": str(path.relative_to(local))},
        })
    result = compose(context, layers)
    return result["values"], repository_data, result["provenance"]


def validate_organization_local_path(
    data: dict[str, Any], repo_data: dict[str, Any], previous_path: str | None,
) -> None:
    """Retain the deferred native-path guard for the effective organization value.

    Every sync_path consumer reads this value. Raise for the local target;
    otherwise restore the prior machine-owned path, never retain a foreign one.
    """
    from .config import RepositoryConfigError, _validate_native_absolute_path

    local_path = repo_data.get("sync", {}).get("targets", {}).get("local", {}).get("path")
    effective = (data.get("sync", {}).get("targets", {}).get("local") or {}).get("path")
    if local_path is not None and effective == local_path:
        try:
            _validate_native_absolute_path(local_path, "sync.local_path")
        except RepositoryConfigError:
            if data["sync"]["target"] == "local":
                raise
            data["sync"]["targets"]["local"]["path"] = previous_path


def acquire_organization_preferences(
    data: dict[str, Any], root: Path | None, path: Path | None,
    machine_data: dict[str, Any], home: Path, *, include_repo: bool,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, LayerOwner]]:
    from .config import DEFAULTS, _deep_merge, _load_repo_config

    repo_data: dict[str, Any] = {}
    if path is not None:
        repo_data = _load_repo_config(path)
        data = _deep_merge(_deep_merge(DEFAULTS, repo_data), machine_data)
    if include_repo and root is not None and not os.environ.get("AGENT_LOGGER_REPO_CONFIG"):
        return load_organization_layers(root, path, repo_data, machine_data, home)
    return data, repo_data, {}
