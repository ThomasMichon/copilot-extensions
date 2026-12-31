"""Windows startup receivers; enrollment remains a separate explicit operation."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import asdict

from agent_procutil.owned_process import OwnedCleanupError
from zdd.cutover_lock import CutoverLock, CutoverLockedError

from .automatic_updates_policy import PolicyError, load_policy, state_dir
from .self_install import default_root

SCHEMA = "copilot-extensions.automatic-update-worker"
STATUS_SCHEMA = "copilot-extensions.automatic-update-status"


def execute(args: argparse.Namespace) -> int:
    root = (args.root or default_root()).expanduser().absolute()
    result: dict[str, object] = {
        "schema": STATUS_SCHEMA if args.action == "status" else SCHEMA,
        "version": 1, "root": str(root),
    }
    try:
        if sys.platform != "win32":
            raise PolicyError("automatic status/startup receivers are currently supported only on Windows")
        from .automatic_updates_cli import _result, require_legacy_root_binding

        require_legacy_root_binding(root)
        if args.action == "status":
            result.update(_result(args, root))
        else:
            current = load_policy(root)
            if current.owner != "manager":
                result.update(
                    policy=asdict(current), state=current.owner,
                    worker={"state": current.owner, "running": False},
                )
            elif args.action == "run":
                from .automatic_updates_runtime import run_worker

                return run_worker(root, standby=args.standby)
            else:
                with CutoverLock(state_dir(root) / "enrollment"):
                    result.update(_result(args, root))
    except OwnedCleanupError:
        raise
    except (OSError, PolicyError, CutoverLockedError, RuntimeError, subprocess.SubprocessError) as exc:
        result.update(state="blocked", reason=str(exc))
    print(json.dumps(result, sort_keys=True, indent=None if args.json else 2))
    worker = result.get("worker")
    if result.get("state") == "blocked":
        return 1
    if args.action == "status":
        return 0
    if isinstance(worker, dict):
        if worker.get("activation") == "blocked":
            return 1
        if worker.get("state") not in ("disabled", "external") and worker.get("running") is not True:
            return 1
    return 0
