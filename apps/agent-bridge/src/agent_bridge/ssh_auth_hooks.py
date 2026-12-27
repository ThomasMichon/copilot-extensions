"""Resolve SSH auth hooks and confirm their shared-connection forwards.

Every live hook's ``-R remote_port:127.0.0.1:local_port`` forward rides the
bridge's shared SSH connection. A hook whose local port is not listening gets
no forward and fails stage ``TARGET_AUTH_ENV`` without stopping the launch.
Hook environment has the lowest precedence: the caller merges it beneath the
target's explicit env, and a later hook wins over an earlier one for a shared
key.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ssh_manager import ConnectionManager, SSHProfileSource
from ssh_manager.confirmed_forwards import ForwardConfirmationError

from .connect import ConnectError, ConnectStage, ConnectTracker

log = logging.getLogger("agent-bridge")

# Auth hook that reverse-forwards the credential relay over SSH. Its port is
# sourced from the daemon's *live* relay (get_live_relay_port) rather than a
# static machines.yaml value, so the relay's actually-bound port is honored and
# machines.yaml need not hardcode the port per machine.
RELAY_HOOK_NAME = "git-credential-relay"


@dataclass
class AuthHookPlan:
    """Forwards for the shared SSH connection, and the hook environment."""

    forwards: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    forward_hooks: list[str] = field(default_factory=list)


def plan_auth_hooks(
    hooks: Iterable[Mapping[str, Any]],
    *,
    tracker: ConnectTracker,
    port_alive: Callable[[int], bool],
    explicit_remote_loopback: bool = False,
) -> AuthHookPlan:
    """Resolve ``hooks`` into forwards and env, recording stage TARGET_AUTH_ENV's outcome.

    The caller starts the stage before it resolves ``hooks`` to the live relay
    port, so that lookup is part of the stage.
    """
    plan = AuthHookPlan()
    dead_ports: list[int] = []
    for hook in hooks:
        local_port = hook.get("local_port", 0)
        remote_port = hook.get("remote_port") or local_port
        hook_name = hook.get("name", "unknown")
        if local_port:
            if not port_alive(local_port):
                dead_ports.append(local_port)
                log.warning(
                    "Auth hook '%s': local port %d is not listening -- "
                    "skipping port forward (auth may not work on remote)",
                    hook_name, local_port,
                )
            else:
                listener = f"127.0.0.1:{remote_port}" if explicit_remote_loopback else str(remote_port)
                plan.forwards.append(f"-R {listener}:127.0.0.1:{local_port}")
                plan.forward_hooks.append(str(hook_name))
                log.info(
                    "Auth hook '%s': forwarding remote:%d -> local:%d",
                    hook_name, remote_port, local_port,
                )
        hook_env = hook.get("env", {})
        if hook_env:
            plan.env.update(hook_env)
            log.info(
                "Auth hook '%s': injecting env vars: %s",
                hook_name, list(hook_env.keys()),
            )
    if dead_ports:
        tracker.failed(
            ConnectStage.TARGET_AUTH_ENV,
            f"auth relay local port(s) not listening: {dead_ports}",
            retryable=False,
        )
    else:
        tracker.reached(
            ConnectStage.TARGET_AUTH_ENV,
            f"forwards={len(plan.forwards)} env={list(plan.env.keys())}",
        )
    return plan


async def connect_with_auth_hooks(
    manager: ConnectionManager, host: str, source: SSHProfileSource, hooks: AuthHookPlan,
    tracker: ConnectTracker, connect_timeout: float | None,
) -> None:
    tracker.started(ConnectStage.SSH_TO_TARGET, f"host={host}")
    deadline = None if connect_timeout is None else time.monotonic() + connect_timeout
    attempt = 0
    backoff = 2.0
    while True:
        attempt += 1
        try:
            session_forwards = hooks.forwards or None
            confirm = bool(session_forwards) and manager.platform.supports_control_master
            await manager.ensure_connected(
                host, source, port_forwards=session_forwards,
                **({"confirm_session_remote_forwards": True} if confirm else {}),
            )
        except ForwardConfirmationError as exc:
            names = (
                [hooks.forward_hooks[exc.index]]
                if exc.index is not None else hooks.forward_hooks
            )
            detail = f"SSH could not confirm forwarding for auth hook(s): {', '.join(names)}"
            tracker.failed(ConnectStage.TARGET_AUTH_ENV, detail, retryable=False)
            raise ConnectError(ConnectStage.TARGET_AUTH_ENV, detail, retryable=False) from None
        except (ConnectionError, TimeoutError) as exc:
            if deadline is None or time.monotonic() + backoff >= deadline:
                detail = f"Failed to establish SSH connection to {host}: {exc}"
                tracker.failed(ConnectStage.SSH_TO_TARGET, detail, retryable=True)
                raise ConnectError(
                    ConnectStage.SSH_TO_TARGET, detail, retryable=True, cause=exc,
                ) from exc
            log.info(
                "SSH connect to %s not ready (attempt %d): %s -- retrying in %.0fs",
                host, attempt, exc, backoff,
            )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.5, 15.0)
        else:
            tracker.reached(ConnectStage.SSH_TO_TARGET, f"host={host} attempt={attempt}")
            return


async def open_auth_stdio(
    manager: ConnectionManager, host: str, command: str, forwards: list[str],
    tracker: ConnectTracker,
) -> asyncio.subprocess.Process:
    if not forwards or not manager.platform.supports_control_master:
        return await manager.open_stdio_channel(host, command)
    try:
        return await manager.open_stdio_channel(
            host, command, required_session_forwards=forwards,
        )
    except ForwardConfirmationError:
        detail = "SSH connection changed before the session's auth forwards could be used"
        tracker.failed(ConnectStage.TARGET_AUTH_ENV, detail, retryable=False)
        raise ConnectError(ConnectStage.TARGET_AUTH_ENV, detail, retryable=False) from None
