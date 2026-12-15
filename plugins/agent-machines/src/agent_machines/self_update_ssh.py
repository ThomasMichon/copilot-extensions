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
_MACHINES_RELATIVES = (
    Path("machines.yaml"),
    Path(".agent-worktrees/machines.yaml"),  # marketplace-isolation: allow registry
    Path("config/machines.yaml"),
)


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


def has_ssh_topology(discovered_repos: list[Any] | None) -> bool:
    """Return True when any discovered repository directly contains ``machines.yaml``."""
    for repo in discovered_repos or []:
        path = getattr(repo, "path", None)
        if isinstance(path, Path) and path.is_dir() and _repo_has_machines_file(path):
            return True
    return False


def resolve_ssh_driver_cwd(discovered_repos: list[Any] | None) -> Path | None:
    """Pick the best repository directory for ``agent-ssh`` topology discovery.

    Prefers a discovered repository that directly holds ``machines.yaml`` (such
    as the bound configuration repository), then falls back to the first
    discovered repository directory so ``agent-ssh`` can resolve its bound
    external state root without ``--machines``.
    """
    fallback: Path | None = None
    for repo in discovered_repos or []:
        path = getattr(repo, "path", None)
        if not isinstance(path, Path) or not path.is_dir():
            continue
        resolved = path.resolve()
        if _repo_has_machines_file(resolved):
            return resolved
        if fallback is None:
            fallback = resolved
    return fallback


def _parse_driver_result(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema") != _DRIVER_SCHEMA or payload.get("version") != 1:
        return None
    if not isinstance(payload.get("state"), str):
        return None
    return payload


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
    status_payload = _parse_driver_result(status_result.stdout)
    if status_payload is None:
        return StepResult(
            "ssh-driver",
            "error",
            status_result.output or "agent-ssh status returned invalid driver output",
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
    apply_payload = _parse_driver_result(apply_result.stdout)
    if apply_payload is None:
        return StepResult(
            "ssh-driver",
            "error",
            apply_result.output or "agent-ssh setup --apply returned invalid driver output",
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
