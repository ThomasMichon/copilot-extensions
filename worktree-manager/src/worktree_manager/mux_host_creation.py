"""Use the active mux resident as the Windows worktree server's process parent."""

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from agent_remote_driver import mux_creation, worktree_mux_request
from agent_remote_driver.mux_observation import worktree_launch_data_dir


def supported() -> bool:
    return sys.platform == "win32" and not any(
        os.environ.get(name) for name in ("SSH_CLIENT", "SSH_CONNECTION", "SSH_TTY")
    )


def create(payload: dict[str, Any]) -> dict[str, str]:
    contract = worktree_mux_request.KIND
    dispatched = False

    def admit() -> tuple[()]:
        nonlocal dispatched
        dispatched = True
        return ()

    try:
        if not supported():
            raise ValueError("Host-side PSMux creation requires a local Windows resident")
        session, command = worktree_mux_request.parse(payload)
        if os.path.normcase(payload["data_dir"]) != worktree_launch_data_dir():
            return {"contract": contract, "status": "rejected", "reason": "psmux-data-scope-mismatch"}
        i = command.index("-c", 4)
        if not Path(command[i + 1]).is_dir():
            raise ValueError("Worktree launch directory is unavailable")
        completed = mux_creation.run_or_join(
            ["psmux.exe", *command], binary="psmux.exe", session=session,
            prepare=admit, host_side=True,
        )
        if completed is None:
            return {"contract": contract, "status": "joined"}
        pane = completed.stdout.strip()
        if completed.returncode != 0 or (command[4] == "-P" and not re.fullmatch(r"%[0-9]+", pane)):
            raise mux_creation.CreationUncertain("Native mux identity is unconfirmed")
        return {"contract": contract, "status": "created", "pane": pane if command[4] == "-P" else ""}
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        return {"contract": contract, "status": "unknown" if dispatched else "rejected"}
