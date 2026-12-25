"""Read-only legacy trigger inventory before adopting an exclusive update owner."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from .automatic_updates_absence import (
    LEGACY_NAME as LEGACY_NAME,
    SELF_NAME as SELF_NAME,
    path_present,
    read_linux_absence,
)
from .automatic_updates_policy import POLICY_NAME, PolicyError

_MACHINES_CAPABILITIES = {
    "self-sweep-automatic-ownership/v1",
    "runtime-repair-automatic-ownership/v1",
    "fleet-registration-automatic-ownership/v1",
}
_ENGINE_CAPABILITIES = {
    "queued-automatic-ownership/v1",
    "borrowed-engine-automatic-ownership/v1",
}


def _supports(value: object, required: set[str]) -> bool:
    return (
        isinstance(value, list) and all(isinstance(item, str) for item in value)
        and required.issubset(value)
    )


def require_engine_admission(project: str) -> None:
    """Qualify the selected installed receiver, not newer payload metadata."""
    from . import agent_plugin_runtime, engine_client
    from .automatic_updates_process import update_environment
    from .self_install import default_root

    environment = update_environment(default_root())
    selected = agent_plugin_runtime.resolve_installed_plugin_invocation(
        "agent-worktrees", environment=environment,
    )
    if selected is None:
        raise PolicyError(
            "automatic Manager enrollment requires an installed Engine with guarded "
            "automatic execution; prepare it through the canonical installer"
        )
    command, root = selected
    try:
        result = engine_client.run_json(
            project, ["update", "--inventory", "--json"], timeout=60,
            environment=environment, engine_command=command, max_bytes=1024 * 1024,
        )
    except engine_client.EngineCleanupError:
        raise
    except (engine_client.EngineError, OSError, ValueError) as exc:
        raise PolicyError(f"selected Engine automatic-admission observation failed: {exc}") from exc
    if agent_plugin_runtime.resolve_installed_plugin_invocation(
        "agent-worktrees", environment=environment,
    ) != selected:
        raise PolicyError("selected Engine changed during automatic-enrollment observation")
    source = result.get("execution_source")
    if (
        type(result.get("contract")) is not int or result["contract"] != 1
        or not isinstance(source, str) or not Path(source).is_absolute()
        or Path(source).resolve() != root.resolve()
        or not _supports(result.get("automatic_update_capabilities"), _ENGINE_CAPABILITIES)
    ):
        raise PolicyError(
            "selected installed Engine lacks guarded queued/borrowed automatic execution; "
            "update it through the canonical installer before Manager enrollment"
        )


def installed_inventory(*, external_root: Path | None = None) -> dict[str, Any] | None:
    """Use Agent Machines' public read-only seam when it is installed."""
    from . import agent_plugin_runtime
    from .automatic_updates_process import update_environment
    from .self_install import default_root

    environment = update_environment(external_root or default_root())
    if external_root is not None:
        for key in (
            "AGENT_MACHINES_HOME", "AGENT_MACHINES_ROOT", "AGENT_RT_FOLLOW",
            "BASH_ENV", "ENV", "PYTHONHOME", "PYTHONPATH",
        ):
            environment.pop(key, None)
    base = (
        agent_plugin_runtime.resolve_installed_plugin_command(
            "agent-machines", environment=environment, allow_shared_application=True,
        ) if external_root is not None else
        agent_plugin_runtime.resolve_installed_plugin_command("agent-machines")
    )
    if base is None:
        roots = [agent_plugin_runtime.legacy_plugin_root("agent-machines")]
        if external_root is not None and external_root.name == "worktree-manager":
            roots.append(external_root.with_name("agent-machines"))
        if any(
            path_present(root / name)
            for root in roots for name in ("current-version", "deploy-manifest.json")
        ):
            raise PolicyError("Agent Machines installation exists but its inventory runtime is unavailable")
        if external_root is not None and path_present(Path.home() / ".local" / "bin" / "agent-machines"):
            raise PolicyError("scheduled Agent Machines launcher is present but its inventory runtime is unavailable")
        return None
    if external_root is not None:
        from .automatic_updates_scheduled_peer import scheduled_inventory_command

        base = scheduled_inventory_command(Path.home(), base)
        environment.update({
            "AGENT_MACHINES_NO_SELFPROVISION": "1",
            "COPILOT_EXTENSIONS_BOOT_TRACE_LOG_PATH": os.devnull,
            "PYTHONDONTWRITEBYTECODE": "1",
        })
    flags = ["--external-handoff"] if external_root is not None else []
    completed = subprocess.run(
        [*base, "fleet-update", "inventory", "--json", *flags],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=90, check=False,
        env=environment, **no_window_kwargs(),
    )
    if completed.returncode != 0 and not (
        external_root is not None and completed.stdout.strip()
    ):
        raise PolicyError(
            "installed Agent Machines cannot provide legacy update inventory; "
            "update it through the canonical installer before enrollment: "
            + completed.stderr.strip()[:2000]
        )
    try:
        result = json.loads(completed.stdout)
    except ValueError as exc:
        raise PolicyError("Agent Machines returned invalid legacy update inventory") from exc
    if (
        not isinstance(result, dict)
        or result.get("schema") != "copilot-extensions.legacy-update-inventory"
        or type(result.get("version")) is not int or result["version"] != 1
        or type(result.get("ok")) is not bool or type(result.get("adoption_ready")) is not bool
        or not isinstance(result.get("legacy_artifacts"), list)
    ):
        raise PolicyError("unsupported Agent Machines legacy update inventory contract")
    artifacts = result["legacy_artifacts"]
    if (
        len(artifacts) != 2
        or any(not isinstance(item, dict) for item in artifacts)
        or any(not isinstance(item.get("kind"), str) for item in artifacts)
        or {item.get("kind") for item in artifacts} != {"fleet", "self"}
    ):
        raise PolicyError("Agent Machines legacy inventory omitted a required update path")
    if not _supports(result.get("automatic_update_capabilities"), _MACHINES_CAPABILITIES):
        raise PolicyError(
            "installed Agent Machines lacks guarded self-sweep, runtime repair or fleet "
            "registration support; update it through the canonical installer before enrollment"
        )
    if external_root is not None:
        ownership = result.get("ownership")
        if (
            result.get("purpose") != "external-handoff" or not isinstance(ownership, dict)
            or ownership.get("path") != str(external_root / POLICY_NAME)
        ):
            raise PolicyError("Agent Machines did not verify external handoff at the declaration root")
    if (
        completed.returncode != 0 or result["ok"] is not True or result["adoption_ready"] is not True
        or any(
            item.get("blocks_adoption") is not False
            or item.get("inspection_complete") is not True
            or item.get("in_flight") is not False
            or item.get("retirement_required") is not False
            or type(item.get("present")) is not bool
            or (item.get("kind") == "fleet" and item.get("present") is not False)
            for item in artifacts
        )
    ):
        details = "; ".join(str(item.get("detail", "unknown")) for item in artifacts)
        raise PolicyError("legacy update handover is blocked: " + details[:4000])
    return result


def legacy_triggers() -> list[str]:
    if sys.platform != "linux":
        raise PolicyError(
            "legacy scheduler absence requires qualified installed Machines inventory "
            f"on {sys.platform}; no fallback scheduler commands were run"
        )
    config = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")))
    return read_linux_absence(Path.home(), config)


def require_legacy_retired(*, external_root: Path | None = None) -> None:
    inventory = installed_inventory() if external_root is None else installed_inventory(
        external_root=external_root,
    )
    if inventory is not None:
        return
    # An orphaned old manual run needs its owning inventory implementation.
    legacy_state = Path.home() / ".agent-machines"  # marketplace-isolation: allow legacy-compatibility
    for kind in ("self-update", "fleet-update"):
        lock = legacy_state / kind / "sweep.lock.json"
        if path_present(lock):
            raise PolicyError(f"orphaned legacy update lock requires verification: {lock}")
    triggers = legacy_triggers()
    if triggers:
        raise PolicyError(
            "legacy fleet-update triggers require explicit retirement/in-flight checks before "
            "enrollment: " + ", ".join(triggers)
        )
