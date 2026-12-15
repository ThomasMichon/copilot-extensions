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
_WORKTREES_CONFIGS = (
    # marketplace-isolation: allow registry
    Path(".copilot-extensions/agent-worktrees/config.yaml"),
    Path(".agent-worktrees/config.yaml"),  # marketplace-isolation: allow registry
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


def _repo_has_worktrees_config(root: Path) -> bool:
    for relative in _WORKTREES_CONFIGS:
        candidate = root / relative
        try:
            if stat.S_ISREG(candidate.stat().st_mode):
                return True
        except OSError:
            continue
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


def _candidate_cwds(discovered_repos: list[Any] | None) -> list[Path | None]:
    """Ordered candidate repository directories for ``agent-ssh`` topology discovery.

    Places repos directly containing ``machines.yaml`` first, then adopted
    Worktrees repos (canonical or legacy config), then any remaining discovered
    repo directories so an unrelated or unbound repo does not shadow a later
    applicable topology.
    """
    direct: list[Path] = []
    worktrees: list[Path] = []
    other: list[Path] = []
    seen: set[Path] = set()
    for repo in discovered_repos or []:
        path = getattr(repo, "path", None)
        if not isinstance(path, Path) or not path.is_dir():
            continue
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if _repo_has_machines_file(resolved):
            direct.append(resolved)
        elif _repo_has_worktrees_config(resolved):
            worktrees.append(resolved)
        else:
            other.append(resolved)
    ordered: list[Path | None] = [*direct, *worktrees, *other]
    return ordered or [None]


def resolve_ssh_driver_cwd(discovered_repos: list[Any] | None) -> Path | None:
    """Pick the highest-priority repository directory for ``agent-ssh`` discovery."""
    return _candidate_cwds(discovered_repos)[0]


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


def _is_inapplicable_topology(detail: str) -> bool:
    low = detail.casefold()
    return (
        low.startswith("no machines.yaml")
        or "is not declared in machines.yaml" in low
        or "no machines.yaml entry matches local hostname" in low
    )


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

    status_argv = _driver_argv(prefix, "status", machine=machine, apply=False)
    selected_cwd: Path | None = None
    status_result: CommandResult | None = None
    status_payload: dict[str, Any] | None = None
    status_err: str | None = None
    last_skipped_detail = ""
    for candidate_cwd in _candidate_cwds(discovered_repos):
        res = runner(status_argv, cwd=candidate_cwd, timeout=300)
        payload, err = _parse_driver_result(res)
        if payload is not None and str(payload["state"]) == "failed":
            detail_text = str(payload.get("detail") or "").strip()
            if _is_inapplicable_topology(detail_text):
                last_skipped_detail = detail_text
                status_result = res
                continue
        selected_cwd = candidate_cwd
        status_result = res
        status_payload = payload
        status_err = err
        break

    if status_payload is None or status_result is None:
        if last_skipped_detail and status_err is None and status_result is not None:
            return StepResult(
                "ssh-driver",
                "skipped",
                last_skipped_detail,
                command=status_result.argv,
            )
        return StepResult(
            "ssh-driver",
            "error",
            status_err
            or (status_result.output if status_result is not None else "")
            or "agent-ssh status returned invalid driver output",
            command=status_result.argv if status_result is not None else status_argv,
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
    apply_result = runner(apply_argv, cwd=selected_cwd, timeout=900)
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
