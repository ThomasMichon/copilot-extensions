"""Verify the installed startup receiver before publishing Windows consent."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
import subprocess

from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned

from .automatic_updates_observation_cli import SCHEMA, WORKER_CAPABILITY
from .automatic_updates_policy import PolicyError
from .automatic_updates_process import selected_command, update_environment


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate observation field: {key}")
        result[key] = value
    return result


def require_windows_worker(root: Path) -> list[str]:
    command = selected_command(root, ["automatic-updates", "capabilities", "--json"])
    try:
        response = run_caller_owned(
            command, timeout=60, max_stdout_bytes=65536, max_stderr_bytes=65536,
            env=update_environment(root),
            budget=OwnedExecutionBudget.from_timeout(59, cleanup_reserve=2),
        )
    except OwnedCleanupError:
        raise
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise PolicyError(f"selected Manager startup support is unconfirmed: {exc}") from exc
    if selected_command(root, ["automatic-updates", "capabilities", "--json"]) != command:
        raise PolicyError("selected Manager changed during startup-support observation")
    if response.returncode:
        raise PolicyError(
            "selected Manager cannot report startup support; update it through the canonical "
            "installer before automatic enrollment: "
            + str(response.stderr or response.stdout).strip()[:2000]
        )
    try:
        reply = json.loads(response.stdout, object_pairs_hook=_unique)
    except (ValueError, UnicodeError) as exc:
        raise PolicyError("selected Manager returned invalid startup-support JSON") from exc
    names = reply.get("capabilities") if isinstance(reply, dict) else None
    if (
        not isinstance(reply, dict) or reply.get("schema") != SCHEMA
        or type(reply.get("version")) is not int or reply["version"] != 1
        or not isinstance(names, list)
        or any(not isinstance(name, str) or not name.strip() for name in names)
        or WORKER_CAPABILITY not in names
    ):
        raise PolicyError(
            "selected Manager lacks the Windows worker receiver; update it through the "
            "canonical installer before automatic enrollment"
        )
    return command


@contextmanager
def hold_windows_selection(root: Path, expected: list[str]) -> Iterator[None]:
    from .self_install import _runtime_installer

    runtime = _runtime_installer().runtime
    with runtime._publication_lease(root, timeout=0):
        if selected_command(root, ["automatic-updates", "capabilities", "--json"]) != expected:
            raise PolicyError("selected Manager changed before automatic-enrollment publication")
        yield
