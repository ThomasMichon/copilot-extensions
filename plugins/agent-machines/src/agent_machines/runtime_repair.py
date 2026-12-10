"""Use the selected Engine's executor for automatic runtime repairs."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned
from agent_procutil.owned_budget import OwnedExecutionBudget
from configuration_context.footprint import (
    application_root, retained_runtime_sdk, worktrees_runtime_root,
)
from configuration_context.runtime import deployed_runtime_python

from . import _peer_launch, resources

INVENTORY_LIMIT = 1024 * 1024
REQUIRED_CAPABILITIES = {
    "queued-automatic-ownership/v1",
    "borrowed-engine-automatic-ownership/v1",
}
DELEGATION_SCHEMA = "copilot-extensions.project-update-delegation"


class CommandRunner(Protocol):
    def __call__(
        self, argv: list[str], *, timeout: int,
        environment: dict[str, str] | None = None,
    ) -> resources.RunOutcome: ...


@dataclass(frozen=True)
class EngineSelection:
    """One retained receiver for both observation and execution."""

    prefix: list[str]
    root: Path
    environment: dict[str, str]


def _repair_environment() -> dict[str, str]:
    environment = _peer_launch.legacy_peer_environment(dict(os.environ))
    for key in (
        "AGENT_CONFIGURATION_CONTEXT", "COPILOT_PLUGIN_INSTALL_STAGED",
        "COPILOT_PLUGIN_STAGED_FROM",
    ):
        environment.pop(key, None)
    return environment


def _application_engine(application: Path) -> EngineSelection:
    """The sibling Worktrees application, resolved through this slot's retained helper."""
    root = worktrees_runtime_root(application)
    marker = root / ".installation-ownership.json"
    if marker.exists() or marker.is_symlink():
        raise ValueError("application repair receiver has installation-cell ownership")
    path = retained_runtime_sdk()
    if path is None:
        raise ValueError("automatic runtime repair has no retained runtime resolver")
    from configuration_context.readiness import qualify_resolver

    qualify_resolver(path, "agent-machines", "agent_machines")
    sdk = _peer_launch._load_primitive(path, "_machines_repair_runtime")
    python = sdk.resolve_python(root)
    if python is None:
        raise ValueError("automatic runtime repair has no ready installed Engine")
    python = Path(python)
    identity = _peer_launch.retained_runtime_identity(root, python, "agent_worktrees")
    prefix = _peer_launch.retained_runtime_prefix(
        root, python, "agent_worktrees", runtime_identity=identity,
    )
    return EngineSelection(prefix, root, _repair_environment())


def select_engine(home: Path) -> EngineSelection:
    """Resolve the installed peer without provisioning or PATH discovery."""
    own_root = Path(os.environ.get("AGENT_RT_ROOT") or home / ".agent-machines")
    raw = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "")
    if not raw and (
        own_root.name == "agent-machines" and own_root.parent.name == "plugins"
        and own_root.parent.parent.parent.name == "marketplaces"
    ):
        raw = str(own_root / "install.json")
    if raw:
        own = _peer_launch.validate_owner("agent-machines", own_root, raw)
        prefix, _python = _peer_launch.pinned_launch_prefix(
            "agent-machines", own_root, raw, "agent-worktrees",
        )
        return EngineSelection(
            prefix, Path(own["cellRoot"]) / "plugins" / "agent-worktrees",
            dict(os.environ),
        )
    application = application_root("agent-machines", origin=__file__)
    if application is not None:
        return _application_engine(application)
    if own_root.resolve() != (home / ".agent-machines").resolve():
        raise ValueError("automatic runtime repair has no qualified Machines owner")
    root = home / ".agent-worktrees"
    marker = root / ".installation-ownership.json"
    if marker.exists() or marker.is_symlink():
        raise ValueError("legacy repair receiver has installation-cell ownership")
    environment = _repair_environment()
    python = deployed_runtime_python(
        root, resolver=own_root / "bin" / (
            "resolve-runtime.ps1" if os.name == "nt" else "resolve-runtime.sh"
        ),
        environment=environment, runner=run_caller_owned,
    )
    if python is None:
        raise ValueError("automatic runtime repair has no ready installed Engine")
    identity = _peer_launch.retained_runtime_identity(root, python, "agent_worktrees")
    prefix = _peer_launch.retained_runtime_prefix(
        root, python, "agent_worktrees", runtime_identity=identity,
    )
    environment["AGENT_HOME"] = str(home)
    return EngineSelection(prefix, root, environment)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate inventory field: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> object:
    raise ValueError(f"non-JSON inventory constant: {value}")


def settle_transport_cleanup(error: Exception) -> None:
    """Settle retained transport resources or propagate their exact custody."""
    pending: list[BaseException] = [error]
    visited: set[int] = set()
    deadline = time.monotonic() + 5
    while pending:
        retained = pending.pop()
        if id(retained) in visited:
            continue
        visited.add(id(retained))
        if isinstance(retained, OwnedCleanupError):
            try:
                retained.retry_cleanup(deadline=deadline)
            except Exception as cleanup_error:
                raise retained from cleanup_error
        else:
            pending.extend(
                nested for nested in (retained.__cause__, retained.__context__)
                if nested is not None
            )


def run_command(
    argv: list[str], *, timeout: int, environment: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> resources.RunOutcome:
    """Run the retained receiver with explicit routing and bounded custody."""
    if environment is None:
        raise ValueError("selected Engine execution requires its explicit environment")
    response_margin = min(1.0, timeout / 10)
    budget = OwnedExecutionBudget(
        deadline=time.monotonic() + timeout - response_margin,
        cleanup_reserve=min(5.0, (timeout - response_margin) / 4),
    )
    result = run_caller_owned(
        argv, env=environment, cwd=cwd, timeout=timeout,
        max_stdout_bytes=INVENTORY_LIMIT, max_stderr_bytes=INVENTORY_LIMIT,
        budget=budget,
    )
    return resources.RunOutcome(result.returncode, result.stdout or "", result.stderr or "")


def qualify_engine(
    selection: EngineSelection, *, runner: CommandRunner, timeout: int = 60,
    project: str | None = None,
) -> None:
    """Require actual receiver support before sending automatic update intent."""
    result = runner(
        [*selection.prefix, *(["-p", project] if project else []), "update", "--inventory", "--json"],
        timeout=timeout, environment=selection.environment,
    )
    if result.returncode:
        raise ValueError(
            f"selected Engine inventory exited {result.returncode}: "
            f"{(result.stderr or result.stdout).strip()[:200]}"
        )
    if len(result.stdout.encode("utf-8")) > INVENTORY_LIMIT:
        raise ValueError("selected Engine inventory exceeds the read bound")
    data = json.loads(
        result.stdout, object_pairs_hook=_unique_object, parse_constant=_invalid_constant,
    )
    if not isinstance(data, dict) or type(data.get("contract")) is not int or data["contract"] != 1:
        raise ValueError("selected Engine inventory contract is unsupported")
    source = data.get("execution_source")
    if (
        not isinstance(source, str) or not Path(source).is_absolute()
        or Path(source).resolve() != selection.root.resolve()
    ):
        raise ValueError("selected Engine inventory belongs to another installation")
    capabilities = data.get("automatic_update_capabilities")
    if (
        not isinstance(capabilities, list)
        or not all(isinstance(item, str) for item in capabilities)
        or not REQUIRED_CAPABILITIES.issubset(capabilities)
    ):
        raise ValueError("selected Engine lacks guarded automatic runtime repair support")
    delegation = data.get("project_controller_delegation")
    if (
        not isinstance(delegation, dict) or delegation.get("schema") != DELEGATION_SCHEMA
        or type(delegation.get("version")) is not int or delegation["version"] != 1
        or delegation.get("isolated_runtime_phase") is not True
    ):
        raise ValueError("selected Engine lacks isolated runtime repair support")


def repair_command(
    selection: EngineSelection, name: str, *, runner: CommandRunner,
    project: str | None = None,
) -> list[str]:
    """Select the existing same-version repair form only after qualification."""
    qualify_engine(selection, runner=runner, project=project)
    return [
        *selection.prefix, *(["-p", project] if project else []),
        "update", "--phase", "runtimes", "--plugin", name,
        "--force-runtime", name, "--auto", "--no-manager",
    ]
