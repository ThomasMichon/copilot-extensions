"""Run explicit dependency maintenance in the selected completed SSH runtime."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
import os


def main() -> int:
    payload = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("_ssh_maintenance_runtime", payload / "scripts" / "snapshot_runtime.py")
    if spec is None or spec.loader is None:
        return 126
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    command, environment = adapter.runtime_command(payload, "agent-ssh", dict(os.environ))
    flags = getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0
    if environment.get("AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC", "").strip():
        import json

        try:
            probe = subprocess.run(
                [
                    *command[:-2],
                    "-c",
                    "import agent_ssh.driver_dependencies as m; raise SystemExit(0 if hasattr(m, 'BUDGET_ENV') else 78)",
                ],
                env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10, check=False, creationflags=flags,
            )
            failed_detail = (
                None if probe.returncode == 0 else
                "selected agent-ssh runtime does not support AGENT_SSH_DRIVER_DEPENDENCIES_BUDGET_SEC; "
                "update agent-ssh or unset the budget override"
            )
        except (OSError, subprocess.SubprocessError) as exc:
            failed_detail = (
                f"selected agent-ssh runtime budget-support probe failed: {exc}; "
                "installed SSH runtime selection is preserved"
            )
        if failed_detail is not None:
            print(json.dumps({
                "schema": "agent-ssh.driver-result", "version": 1, "state": "failed",
                "detail": failed_detail,
            }))
            return 1
    return subprocess.call(
        [*command, "driver-dependencies", "--apply", "--json", *sys.argv[1:]],
        env=environment, stdin=subprocess.DEVNULL,
        creationflags=flags,
    )


if __name__ == "__main__":
    raise SystemExit(main())
