"""Reconcile one prepared suite selection with all registered harness demands."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from importlib import import_module
import json
import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING, Literal, cast

from . import harness_state, runtime_source_repository, source_config

if TYPE_CHECKING:
    from . import application_footprints


@dataclass(frozen=True)
class PreparedSuite:
    commit: str
    marketplace: Path
    footprint: Path


@dataclass(frozen=True)
class HarnessPolicy:
    gate_paths: tuple[Path, ...]
    machines: tuple[str, ...]
    index_role: Literal["host", "client", "unconfigured"] | None = None
    vault_state: Literal["configured", "configuration-empty"] | None = None
    fleet_config: Path | None = None
    fleet_target: str | None = None
    activation: Callable[[str], str] | None = None


def fleet_service_roles(path: Path, target: str) -> tuple[str, ...]:
    if not path.is_absolute() or not target:
        raise ValueError("Fleet policy requires an addressed configuration and target machine")
    runtime_source_repository._ordinary(path)
    try:
        owner = import_module("worktree_manager._runtime_assets.scripts.runtime-source-tools.fleet_role_policy.target_policy")
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Fleet policy must be a regular file")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
                raise ValueError("Fleet policy changed during observation")
            raw = stream.read(owner.MAX_BYTES + 1)
        result = owner.service_roles(raw, target)
    except (ImportError, OSError, ValueError) as error:
        raise ValueError("Fleet target policy could not be resolved") from error
    if not isinstance(result, tuple) or not all(isinstance(role, str) for role in result):
        raise ValueError("Invalid Fleet target policy observation")
    return result


def _requires_fleet(policy: HarnessPolicy) -> bool:
    if policy.fleet_config is None and policy.fleet_target is None:
        return False
    if policy.fleet_config is None or not policy.fleet_target or policy.fleet_target not in policy.machines:
        raise ValueError("Fleet policy requires an addressed configuration and target machine")
    return bool(fleet_service_roles(policy.fleet_config, policy.fleet_target))


def registrations(root: Path) -> tuple[str, dict[str, Path]]:
    registry = root / "registry"
    if not root.is_absolute():
        raise ValueError("An absolute suite footprint is required")
    for name in ("footprint.json", "projects.yaml"):
        runtime_source_repository._ordinary(registry / name)
        if not (registry / name).is_file():
            raise ValueError(f"Missing footprint registry input: {name}")
    repos_path = registry / "repos.yaml"
    if repos_path.exists() or repos_path.is_symlink():
        runtime_source_repository._ordinary(repos_path)
        if not repos_path.is_file():
            raise ValueError("Missing footprint registry input: repos.yaml")
    receipt = json.loads((registry / "footprint.json").read_bytes())
    if not isinstance(receipt, dict):
        raise ValueError("Footprint receipt must be a JSON object")
    if (receipt.get("schema"), receipt.get("version"), receipt.get("root")) != (
        "copilot-extensions.suite-footprint", 1, str(root),
    ):
        raise ValueError("Footprint identity mismatch")
    inputs = harness_state.ProfileInputRoots(registry, {})
    projects = harness_state.projects_registry(input_roots=inputs, strict=True)["projects"]
    repos = (
        harness_state.repos_registry(input_roots=inputs, strict=True)
        if repos_path.is_file()
        else {"repos": {}}
    )
    docs = {registry / "projects.yaml": {"projects": projects}, repos_path: repos}
    default = receipt.get("default_project")
    if not isinstance(default, str) or default not in projects:
        raise ValueError("Default harness is not registered")
    anchors = {}
    for name in sorted(projects):
        selected = harness_state.project_anchor_selection(name, input_roots=inputs, reader=docs.__getitem__)
        anchor = Path(os.path.expanduser(selected.anchor)) if selected.anchor else None
        if anchor is None or not anchor.is_absolute() or not anchor.is_dir():
            raise ValueError(f"Registered harness {name} has no available anchor")
        if (anchor / "HEAD").is_file() and (anchor / "objects").is_dir():
            raise ValueError(f"Registered harness {name} requires a materialized worktree, not a Git directory")
        anchors[name] = anchor
    return default, anchors


def registered_plan(
    root: Path, *, resolve: Callable[[str, str], PreparedSuite],
    observe: Callable[[str, Path], HarnessPolicy],
) -> tuple[application_footprints.Application, ...]:
    """Source acquisition and harness-specific policy observations belong to the caller."""
    from . import application_footprints

    default, anchors = registrations(root)
    selection = runtime_source_repository.read(anchors[default], default_repository=source_config.DEFAULT_REPO)
    suite = resolve(selection["repository"], selection["reference"])
    wanted = required_applications(anchors, suite.marketplace, suite.commit, observe)
    apps_root = root / "apps"
    inventory = set(application_footprints.inventory(suite.footprint))
    for app, harnesses in wanted.items():
        if app not in inventory:
            raise ValueError(f"Harness {', '.join(harnesses)} requires {app}, absent from selected commit {suite.commit}")
    return application_footprints.plan(suite.footprint, apps_root, selected=tuple(sorted(wanted)))


def required_applications(
    anchors: dict[str, Path], marketplace: Path, commit: str, observe: Callable[[str, Path], HarnessPolicy],
) -> dict[str, list[str]]:
    from . import repository_suite_roster

    wanted: dict[str, list[str]] = {}
    for name, anchor in anchors.items():
        policy = observe(name, anchor)
        try:
            result = repository_suite_roster.plan(
                anchor, marketplace, gate_paths=policy.gate_paths, machines=policy.machines,
                index_role=policy.index_role, vault_state=policy.vault_state,
            )
            if policy.activation and (missing := result["unresolved"]):
                index_role, vault_state = policy.index_role, policy.vault_state
                if isinstance(missing, list) and "agent-index" in missing:
                    role = policy.activation("agent-index")
                    if role not in ("host", "client", "unconfigured"):
                        raise ValueError("Invalid Index role")
                    index_role = cast(Literal["host", "client", "unconfigured"], role)
                if isinstance(missing, list) and "agent-vault" in missing:
                    state = policy.activation("agent-vault")
                    if state not in ("configured", "configuration-empty"):
                        raise ValueError("Invalid Vault activation")
                    vault_state = cast(Literal["configured", "configuration-empty"], state)
                result = repository_suite_roster.plan(
                    anchor, marketplace, gate_paths=policy.gate_paths, machines=policy.machines,
                    index_role=index_role, vault_state=vault_state,
                )
            fleet = _requires_fleet(policy)
        except (ValueError, OSError) as exc:
            raise ValueError(f"Harness {name}, selected commit {commit}: {exc}") from exc
        if not result["complete"]:
            raise ValueError(f"Harness {name} has unresolved requirements: {result['unresolved']}")
        required = result["required"]
        if not isinstance(required, list):
            raise ValueError(f"Invalid application roster for {name}")
        for app in required:
            wanted.setdefault(app, []).append(name)
        if fleet:
            wanted.setdefault("fleet-manager", []).append(name)
    return wanted
