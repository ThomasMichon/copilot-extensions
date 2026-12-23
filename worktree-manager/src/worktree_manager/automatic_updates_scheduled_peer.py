"""Use the daily sweep's own launcher without admitting first-use provisioning."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

from .automatic_updates_policy import PolicyError

_LAUNCHER_SIZE = 64 * 1024
_READY_FRONT = re.compile(
    rb'#!/usr/bin/env bash\n'
    rb'export PYTHONUTF8=1\n'
    rb'_name="agent-machines"\n'
    rb'_root=[^\r\n]+\n'
    rb'_snapshot_installer_rel=[^\r\n]+\n'
    rb'_resolver="\$_root/bin/resolve-runtime\.sh"\n'
    rb'if \[ ! -f "\$_resolver" \] \|\|\n'
    rb'   ! grep -Fq \'# Trace contract: normal/read-only/ready-v1\' "\$_resolver"; then\n'
    rb'    printf [^\r\n]+\n'
    rb'    exit 126\n'
    rb'fi\n'
    rb'_resolve\(\) \{\n'
    rb'    AGENT_RT_PY=""\n'
    rb'    if \[ -f "\$_resolver" \]; then\n'
    rb'        AGENT_RT_ROOT="\$_root"\n'
    rb'        local AGENT_RT_RESOLVE_TRACE_MODE="\$\{1:-ready\}"\n'
    rb'        \. "\$_resolver"\n'
    rb'        if \[ -n "\$AGENT_RT_PY" \] && \[ "\$_name" = agent-vault \]; then\n'
    rb'            export AGENT_RT_ROOT="\$\{AGENT_RT_ROOT:-\$_root\}"\n'
    rb'            export AGENT_VAULT_HOME="\$AGENT_RT_ROOT"\n'
    rb'        fi\n'
    rb'    fi\n'
    rb'\}\n'
    rb'if \[ "\$_name" = agent-vault \]; then export AGENT_VAULT_HOME="\$_root"; fi\n'
    rb'_resolve\n'
    rb'\[ -n "\$AGENT_RT_PY" \] && exec "\$AGENT_RT_PY" -m "agent_machines" "\$@"\n\n'
    rb'if \[ -n "\$\{AGENT_MACHINES_NO_SELFPROVISION:-\}" \]; then\n'
    rb'    printf [^\r\n]+\n'
    rb'    exit 1\n'
    rb'fi\n'
)


def scheduled_inventory_command(home: Path, selected: list[str]) -> list[str]:
    """Qualify the scheduler's front door, never an ambient PATH launcher."""
    launcher = home / ".local" / "bin" / "agent-machines"
    try:
        info = launcher.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _LAUNCHER_SIZE or not os.access(launcher, os.X_OK):
            raise ValueError("not a bounded ordinary executable")
        with launcher.open("rb") as stream:
            data = stream.read(_LAUNCHER_SIZE + 1)
        if len(data) > _LAUNCHER_SIZE:
            raise ValueError("launcher exceeds the read bound")
        if _READY_FRONT.match(data):
            return [str(launcher)]
        if _is_selected_application_front(home, Path(selected[0]), data):
            return selected
        raise ValueError("no recognized ready-only front for the scheduled runtime")
    except (OSError, ValueError) as exc:
        raise PolicyError(f"scheduled Agent Machines launcher cannot qualify external handoff: {exc}") from exc


def _is_selected_application_front(home: Path, interpreter: Path, data: bytes) -> bool:
    from .footprint_convergence import _expected_frontdoors, _launcher_renderer

    app = home / ".copilot-extensions" / "apps" / "agent-machines"
    slot = interpreter.parent.parent.parent
    if slot.parent != app / "versions" or interpreter.parent.parent.name != ".venv":
        return False
    _, launchers = _expected_frontdoors(
        app, {"state": "observed", "value": slot.name}, _launcher_renderer(),
    )
    return launchers.get("agent-machines") == data
