"""Resolve SSH auth hooks into reverse forwards and launch environment.

Every live hook's ``-R remote_port:127.0.0.1:local_port`` forward rides the
bridge's shared SSH connection. A hook whose local port is not listening gets
no forward and fails stage ``TARGET_AUTH_ENV`` without stopping the launch.
Hook environment has the lowest precedence: the caller merges it beneath the
target's explicit env, and a later hook wins over an earlier one for a shared
key.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .connect import ConnectStage, ConnectTracker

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


def plan_auth_hooks(
    hooks: Iterable[Mapping[str, Any]],
    *,
    tracker: ConnectTracker,
    port_alive: Callable[[int], bool],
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
                plan.forwards.append(f"-R {remote_port}:127.0.0.1:{local_port}")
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
