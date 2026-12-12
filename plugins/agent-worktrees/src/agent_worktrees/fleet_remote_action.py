"""Warm remote worktree action forwarding over reusable SSH channels."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from agent_procutil import no_window_kwargs
from machine_transport import default_shell_for_env_name, wrap_remote_command

from .fleet_mirror import FleetMirrorError
from .fleet_peer_transport import (
    DEFAULT_SERVER_ALIVE_COUNT_MAX,
    DEFAULT_SERVER_ALIVE_INTERVAL,
    PeerSpec,
    _format_windows_command,
)

RemoteAction = Literal["embody", "resume", "stop", "set-startup-policy"]
VALID_REMOTE_ACTIONS: tuple[RemoteAction, ...] = (
    "embody",
    "resume",
    "stop",
    "set-startup-policy",
)
VALID_REMOTE_STARTUP_POLICIES: tuple[str, ...] = (
    "manual",
    "reopen-tab",
    "auto-embody",
)
STARTUP_POLICY_CAPABILITY = "startup-policy-v1"
DEFAULT_REMOTE_ACTION_TIMEOUT_S = 30.0
DEFAULT_CONNECT_TIMEOUT_S = 10
DEFAULT_CONTROL_PERSIST = "10m"
MAX_ACTION_OUTPUT_CHARS = 4096

_SAFE_WORKTREE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_CONTROL_PERSIST = re.compile(r"^(?:yes|no|[0-9]{1,6}[smhd]?)$")


def validate_remote_action(action: object) -> RemoteAction:
    if not isinstance(action, str) or action not in VALID_REMOTE_ACTIONS:
        raise FleetMirrorError(
            f"unsupported remote action {action!r}; expected one of: {', '.join(VALID_REMOTE_ACTIONS)}"
        )
    return cast(RemoteAction, action)


def validate_remote_worktree_id(worktree_id: object) -> str:
    if (
        not isinstance(worktree_id, str)
        or not _SAFE_WORKTREE_ID.fullmatch(worktree_id)
        or worktree_id in {".", ".."}
    ):
        raise FleetMirrorError(f"invalid worktree_id for remote action: {worktree_id!r}")
    return worktree_id


def validate_control_path(control_path: object) -> str:
    if (
        not isinstance(control_path, str)
        or not control_path
        or control_path.startswith("-")
        or len(control_path.encode("utf-8")) > 256
        or any(ord(ch) < 32 for ch in control_path)
    ):
        raise FleetMirrorError("invalid ssh control_path")
    return control_path


@dataclass(frozen=True)
class RemoteActionRequest:
    """Validated remote worktree control operation forwarded to a peer."""

    peer: PeerSpec
    action: RemoteAction
    worktree_id: str
    startup_policy: str | None = None
    fresh: bool = False
    grace_seconds: int | None = None
    peer_capabilities: frozenset[str] | None = None

    def __post_init__(self) -> None:
        validate_remote_action(self.action)
        validate_remote_worktree_id(self.worktree_id)
        if self.action == "set-startup-policy":
            if (
                not isinstance(self.startup_policy, str)
                or self.startup_policy not in VALID_REMOTE_STARTUP_POLICIES
            ):
                raise FleetMirrorError(
                    "set-startup-policy requires startup_policy in: "
                    + ", ".join(VALID_REMOTE_STARTUP_POLICIES)
                )
        elif self.startup_policy is not None:
            raise FleetMirrorError("startup_policy is only valid for set-startup-policy")
        if self.fresh and self.action != "embody":
            raise FleetMirrorError("fresh is only valid for embody")
        if self.grace_seconds is not None:
            if self.action != "stop":
                raise FleetMirrorError("grace_seconds is only valid for stop")
            if type(self.grace_seconds) is not int or not 0 <= self.grace_seconds <= 600:
                raise FleetMirrorError("grace_seconds must be an integer between 0 and 600")


@dataclass(frozen=True)
class RemoteActionResult:
    """Structured outcome of a forwarded remote worktree action."""

    ok: bool
    action: RemoteAction
    origin_env_id: str
    project: str
    worktree_id: str
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    detail: str = ""
    payload: dict[str, Any] | None = None
    unsupported: bool = False

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "action": self.action,
            "origin_env_id": self.origin_env_id,
            "project": self.project,
            "worktree_id": self.worktree_id,
            "exit_code": self.exit_code,
        }
        if self.unsupported:
            out["unsupported"] = True
        if self.detail:
            out["detail"] = self.detail
        if self.payload is not None:
            out["payload"] = self.payload
        if self.stdout:
            out["stdout"] = self.stdout
        if self.stderr:
            out["stderr"] = self.stderr
        return out


def build_remote_action_parts(request: RemoteActionRequest) -> list[str]:
    """Build the exact remote ``agent-worktrees`` argument list for *request*."""
    base = ["agent-worktrees", "--project", request.peer.project]
    if request.action == "embody":
        parts = [*base, "embody", "--worktree-id", request.worktree_id, "--json"]
        if request.fresh:
            parts.append("--fresh")
        return parts
    if request.action == "resume":
        return [*base, "embody", "--worktree-id", request.worktree_id, "--resume-head", "--json"]
    if request.action == "stop":
        parts = [*base, "restart", request.worktree_id, "--json"]
        if request.grace_seconds is not None:
            parts.extend(["--settle-timeout", str(request.grace_seconds)])
        return parts
    assert request.startup_policy is not None
    return [
        *base,
        "status",
        "--worktree-id",
        request.worktree_id,
        "--startup-policy",
        request.startup_policy,
        "--json",
    ]


def build_remote_action_command(request: RemoteActionRequest) -> str:
    """Format the remote shell command respecting Windows vs POSIX peer quoting."""
    parts = build_remote_action_parts(request)
    if request.peer.platform == "windows":
        return _format_windows_command(parts, shell=request.peer.shell or "pwsh")
    raw = " ".join(shlex.quote(part) for part in parts)
    shell = request.peer.shell or default_shell_for_env_name(request.peer.platform, "")
    return wrap_remote_command(shell, raw)


def build_ssh_action_argv(
    request: RemoteActionRequest,
    *,
    ssh_binary: str = "ssh",
    control_path: str | None = None,
    control_persist: str = DEFAULT_CONTROL_PERSIST,
    connect_timeout_s: int = DEFAULT_CONNECT_TIMEOUT_S,
    server_alive_interval: int = DEFAULT_SERVER_ALIVE_INTERVAL,
    server_alive_count_max: int = DEFAULT_SERVER_ALIVE_COUNT_MAX,
) -> list[str]:
    """Build a headless SSH invocation reusing a warm ``ControlMaster`` socket when supplied."""
    if type(connect_timeout_s) is not int or not 1 <= connect_timeout_s <= 120:
        raise FleetMirrorError("connect_timeout_s must be an integer between 1 and 120")
    argv = [
        ssh_binary,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout_s}",
        "-o",
        f"ServerAliveInterval={int(server_alive_interval)}",
        "-o",
        f"ServerAliveCountMax={int(server_alive_count_max)}",
    ]
    if control_path is not None:
        clean_path = validate_control_path(control_path)
        if not isinstance(control_persist, str) or not _SAFE_CONTROL_PERSIST.fullmatch(control_persist):
            raise FleetMirrorError(f"invalid control_persist: {control_persist!r}")
        argv.extend([
            "-o",
            "ControlMaster=auto",
            "-o",
            f"ControlPersist={control_persist}",
            "-o",
            f"ControlPath={clean_path}",
        ])
    argv.extend([
        "-T",
        "--",
        request.peer.ssh_alias,
        build_remote_action_command(request),
    ])
    return argv


ActionRunner = Callable[[list[str], float], tuple[int, str, str]]


def _default_runner(argv: list[str], timeout_s: float) -> tuple[int, str, str]:
    proc = subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
        **no_window_kwargs(),
    )
    return int(proc.returncode), proc.stdout or "", proc.stderr or ""


def _parse_json_object(raw: str) -> dict[str, Any] | None:
    stripped = raw.strip()
    if not stripped:
        return None
    for candidate in (stripped, *[line.strip() for line in reversed(stripped.splitlines()) if line.strip()]):
        if not candidate.startswith("{"):
            continue
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def execute_remote_action(
    request: RemoteActionRequest,
    *,
    timeout_s: float = DEFAULT_REMOTE_ACTION_TIMEOUT_S,
    ssh_binary: str = "ssh",
    control_path: str | None = None,
    control_persist: str = DEFAULT_CONTROL_PERSIST,
    connect_timeout_s: int = DEFAULT_CONNECT_TIMEOUT_S,
    runner: ActionRunner | None = None,
) -> RemoteActionResult:
    """Forward one validated remote action over SSH and return a structured result."""
    if timeout_s <= 0:
        raise FleetMirrorError("timeout_s must be positive")
    if (
        request.action == "set-startup-policy"
        and request.peer_capabilities is not None
        and STARTUP_POLICY_CAPABILITY not in request.peer_capabilities
    ):
        return RemoteActionResult(
            ok=False,
            action=request.action,
            origin_env_id=request.peer.origin_env_id,
            project=request.peer.project,
            worktree_id=request.worktree_id,
            exit_code=2,
            detail="unsupported-remote-operation: peer lacks startup-policy-v1 capability",
            unsupported=True,
        )
    argv = build_ssh_action_argv(
        request,
        ssh_binary=ssh_binary,
        control_path=control_path,
        control_persist=control_persist,
        connect_timeout_s=connect_timeout_s,
    )
    run_fn = runner if runner is not None else _default_runner
    try:
        rc, stdout, stderr = run_fn(argv, float(timeout_s))
    except subprocess.TimeoutExpired:
        return RemoteActionResult(
            ok=False,
            action=request.action,
            origin_env_id=request.peer.origin_env_id,
            project=request.peer.project,
            worktree_id=request.worktree_id,
            exit_code=124,
            detail=f"remote action timed out after {timeout_s:.1f}s",
        )
    except OSError as exc:
        return RemoteActionResult(
            ok=False,
            action=request.action,
            origin_env_id=request.peer.origin_env_id,
            project=request.peer.project,
            worktree_id=request.worktree_id,
            exit_code=127,
            detail=f"failed to launch ssh: {exc}",
        )

    bounded_out = stdout[:MAX_ACTION_OUTPUT_CHARS]
    bounded_err = stderr[:MAX_ACTION_OUTPUT_CHARS]
    payload = _parse_json_object(bounded_out)
    ok = rc == 0 and (payload is None or payload.get("ok") is not False)
    unsupported = False
    detail = ""
    if not ok:
        if (
            request.action == "set-startup-policy"
            and rc == 2
            and "--startup-policy" in bounded_err
            and "unrecognized arguments" in bounded_err.lower()
        ):
            unsupported = True
            detail = "unsupported-remote-operation: remote agent-worktrees does not support --startup-policy"
        elif payload and isinstance(payload.get("error"), str):
            detail = payload["error"]
        else:
            detail = (bounded_err.strip() or bounded_out.strip() or f"ssh exited with status {rc}")[:240]
    return RemoteActionResult(
        ok=ok,
        action=request.action,
        origin_env_id=request.peer.origin_env_id,
        project=request.peer.project,
        worktree_id=request.worktree_id,
        exit_code=rc,
        stdout=bounded_out,
        stderr=bounded_err,
        detail=detail,
        payload=payload,
        unsupported=unsupported,
    )
