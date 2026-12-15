"""Generic driver-based SSH convergence for unattended ``agent-machines`` updates.

Invokes ``agent-ssh status --json`` against the calling machine's resolved
``machines.yaml`` topology and, only when drift is reported (``state == "planned"``),
runs one bounded non-interactive ``agent-ssh setup --apply --json`` pass.

This replaces dtssh-only watchdog assumptions with the generic ``ssh.driver``
contract (for example ``fleet-manager:gateway-ssh``) while keeping interactive
authentication requests strictly non-blocking (``deferred``).
"""

from __future__ import annotations

import json
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .self_update_dtssh import _agent_ssh_argv_prefix
from .self_update_types import CommandResult, StepResult, default_command_runner

_DRIVER_SCHEMA = "agent-ssh.driver-result"
_STATE_EXIT: dict[str, int] = {
    "ready": 0,
    "planned": 0,
    "applied": 0,
    "operator-action-required": 2,
    "failed": 1,
}
_MACHINES_RELATIVES = (
    Path("machines.yaml"),
    Path(".agent-worktrees/machines.yaml"),  # marketplace-isolation: allow registry
    Path("config/machines.yaml"),
)
_WORKTREES_CONFIG = Path(".agent-worktrees/config.yaml")  # marketplace-isolation: allow registry


def _repo_has_machines_file(root: Path) -> bool:
    for relative in _MACHINES_RELATIVES:
        candidate = root / relative
        try:
            mode = candidate.stat().st_mode
        except OSError:
            continue
        if stat.S_ISREG(mode):
            return True
    return False


def _repo_has_worktrees_config(root: Path) -> bool:
    candidate = root / _WORKTREES_CONFIG
    try:
        return stat.S_ISREG(candidate.stat().st_mode)
    except OSError:
        return False


def has_ssh_topology(discovered_repos: list[Any] | None) -> bool:
    """Return True when any discovered repo holds ``machines.yaml`` or a bound state config."""
    for repo in discovered_repos or []:
        path = getattr(repo, "path", None)
        if not isinstance(path, Path) or not path.is_dir():
            continue
        if _repo_has_machines_file(path) or _repo_has_worktrees_config(path):
            return True
    return False


def resolve_ssh_driver_cwd(discovered_repos: list[Any] | None) -> Path | None:
    """Pick the best repository directory for ``agent-ssh`` topology discovery.

    Prefers a discovered repository that directly holds ``machines.yaml`` (such
    as the bound configuration repository), then an adopted worktrees repository
    (so ``agent-ssh`` resolves its bound external state root without ``--machines``),
    then the first discovered repository directory.
    """
    worktrees_candidate: Path | None = None
    fallback: Path | None = None
    for repo in discovered_repos or []:
        path = getattr(repo, "path", None)
        if not isinstance(path, Path) or not path.is_dir():
            continue
        resolved = path.resolve()
        if _repo_has_machines_file(resolved):
            return resolved
        if worktrees_candidate is None and _repo_has_worktrees_config(resolved):
            worktrees_candidate = resolved
        if fallback is None:
            fallback = resolved
    return worktrees_candidate or fallback


def _parse_driver_result(result: CommandResult) -> tuple[dict[str, Any] | None, str | None]:
    text = result.stdout.strip()
    if not text:
        return None, None
    try:
        payload = json.loads(text)
    except ValueError:
        return None, None
    if not isinstance(payload, dict):
        return None, None
    if payload.get("schema") != _DRIVER_SCHEMA or payload.get("version") != 1:
        return None, None
    state = payload.get("state")
    if not isinstance(state, str) or state not in _STATE_EXIT:
        return None, None
    expected_rc = _STATE_EXIT[state]
    if result.returncode != expected_rc:
        return (
            None,
            f"agent-ssh exited {result.returncode} with mismatched driver state '{state}' "
            f"(expected exit {expected_rc})",
        )
    return payload, None


def _driver_argv(prefix: list[str], verb: str, *, machine: str | None, apply: bool) -> list[str]:
    argv = [*prefix, verb]
    if apply:
        argv.append("--apply")
    if machine:
        argv.extend(["--machine", machine])
    argv.append("--json")
    return argv


def converge_ssh_driver(
    *,
    discovered_repos: list[Any] | None = None,
    machine: str | None = None,
    runner: Callable[..., CommandResult] = default_command_runner,
) -> StepResult:
    """Check ``agent-ssh status`` and run one bounded ``agent-ssh setup --apply`` on drift."""
    prefix = _agent_ssh_argv_prefix()
    if prefix is None:
        return StepResult(
            "ssh-driver", "skipped", "agent-ssh is not installed on this machine",
        )

    cwd = resolve_ssh_driver_cwd(discovered_repos)
    status_argv = _driver_argv(prefix, "status", machine=machine, apply=False)
    status_result = runner(status_argv, cwd=cwd, timeout=300)
    status_payload, status_err = _parse_driver_result(status_result)
    if status_payload is None:
        return StepResult(
            "ssh-driver",
            "error",
            status_err
            or status_result.output
            or "agent-ssh status returned invalid driver output",
            command=status_result.argv,
        )

    state = str(status_payload["state"])
    detail = str(status_payload.get("detail") or "").strip()
    if state == "ready":
        return StepResult(
            "ssh-driver",
            "ok",
            detail or "SSH driver is ready",
            command=status_result.argv,
        )
    if state == "operator-action-required":
        return StepResult(
            "ssh-driver",
            "deferred",
            detail or "SSH driver requires operator authentication",
            command=status_result.argv,
        )
    if state == "failed":
        if detail.casefold().startswith("no machines.yaml"):
            return StepResult(
                "ssh-driver",
                "skipped",
                detail,
                command=status_result.argv,
            )
        return StepResult(
            "ssh-driver",
            "error",
            detail or status_result.output or "agent-ssh status failed",
            command=status_result.argv,
        )
    if state != "planned":
        return StepResult(
            "ssh-driver",
            "error",
            detail or f"unexpected agent-ssh status state: {state}",
            command=status_result.argv,
        )

    apply_argv = _driver_argv(prefix, "setup", machine=machine, apply=True)
    apply_result = runner(apply_argv, cwd=cwd, timeout=900)
    apply_payload, apply_err = _parse_driver_result(apply_result)
    if apply_payload is None:
        return StepResult(
            "ssh-driver",
            "error",
            apply_err
            or apply_result.output
            or "agent-ssh setup --apply returned invalid driver output",
            command=apply_result.argv,
        )

    apply_state = str(apply_payload["state"])
    apply_detail = str(apply_payload.get("detail") or "").strip()
    if apply_state in {"applied", "ready"}:
        return StepResult(
            "ssh-driver",
            "changed",
            apply_detail or "converged SSH driver",
            command=apply_result.argv,
        )
    if apply_state == "operator-action-required":
        return StepResult(
            "ssh-driver",
            "deferred",
            apply_detail or "SSH driver setup requires operator authentication",
            command=apply_result.argv,
        )
    return StepResult(
        "ssh-driver",
        "error",
        apply_detail or apply_result.output or "agent-ssh setup --apply failed",
        command=apply_result.argv,
    )
