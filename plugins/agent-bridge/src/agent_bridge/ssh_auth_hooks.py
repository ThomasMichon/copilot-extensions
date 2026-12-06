"""Resolve SSH auth hooks into reverse forwards and environment for a launch.

The SSH connection (its ControlMaster) carries each live hook's declared
``-R remote_port:127.0.0.1:local_port`` forward. A Session-Host-hosted SSH
client must outlive that connection, so it cannot share those listeners: it
owns one forward per live hook on a session port of its own and rewrites the
hook environment that names the declared port, which is how the far side
(for example the git credential helper reading ``LC_GIT_CREDENTIAL_RELAY``)
finds the listener.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .connect import ConnectError, ConnectStage, ConnectTracker

log = logging.getLogger("agent-bridge")

# Below Linux's default ephemeral range (32768-60999) and the Windows dynamic
# range (49152-65535), so an outbound connection on the far side is unlikely
# to hold the port. A listener that is taken anyway ends the client
# (ExitOnForwardFailure) instead of leaving it without a forward, unless the
# SSH profile declares best-effort forwards of its own; see
# ``ConnectionManager.direct_stdio_command``.
SESSION_PORT_RANGE = range(20000, 32768)


@dataclass
class AuthHookPlan:
    """Forwards and environment derived from a target's auth hooks."""

    forwards: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    owned_forwards: list[str] = field(default_factory=list)
    owned_env: dict[str, str] = field(default_factory=dict)


def _session_port(reserved: set[int], rng: random.Random) -> int:
    while True:
        port = rng.choice(SESSION_PORT_RANGE)
        if port not in reserved:
            reserved.add(port)
            return port


def plan_auth_hooks(
    hooks: Iterable[Mapping[str, Any]],
    *,
    host: str,
    tracker: ConnectTracker,
    port_alive: Callable[[int], bool],
    own_forwards: bool = False,
    rng: random.Random | None = None,
) -> AuthHookPlan:
    """Resolve ``hooks`` (stage TARGET_AUTH_ENV) into forwards and env.

    ``forwards`` and ``env`` are the declared wiring for the SSH connection.
    With ``own_forwards``, each live hook also gets a session-owned forward
    (``owned_forwards``) on a distinct port from :data:`SESSION_PORT_RANGE`,
    and ``owned_env`` maps every env name whose value is the hook's declared
    remote port to that session port. A live hook whose env names no port
    cannot tell the far side where its own listener is, so it raises a
    non-retryable :class:`ConnectError` rather than launching without it.
    """
    tracker.started(ConnectStage.TARGET_AUTH_ENV, f"host={host}")
    plan = AuthHookPlan()
    live: list[tuple[str, int, int, Mapping[str, Any]]] = []
    dead_ports: list[int] = []
    for hook in hooks:
        local_port = hook.get("local_port", 0)
        remote_port = hook.get("remote_port") or local_port
        hook_name = hook.get("name", "unknown")
        hook_env = hook.get("env", {})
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
                live.append((hook_name, local_port, remote_port, hook_env or {}))
                log.info(
                    "Auth hook '%s': forwarding remote:%d -> local:%d",
                    hook_name, remote_port, local_port,
                )
        if hook_env:
            plan.env.update(hook_env)
            log.info(
                "Auth hook '%s': injecting env vars: %s",
                hook_name, list(hook_env.keys()),
            )
    if own_forwards:
        rng = rng or random.SystemRandom()
        reserved = {remote for _, _, remote, _ in live}
        for hook_name, local_port, remote_port, hook_env in live:
            names = [k for k, v in hook_env.items() if str(v) == str(remote_port)]
            if not names:
                msg = (
                    f"Auth hook '{hook_name}' forwards remote port {remote_port}, "
                    "but none of its env values names that port; a hosted SSH "
                    "session owns its forward on its own port and cannot tell "
                    "the far side where it is"
                )
                tracker.failed(ConnectStage.TARGET_AUTH_ENV, msg, retryable=False)
                raise ConnectError(ConnectStage.TARGET_AUTH_ENV, msg, retryable=False)
            port = _session_port(reserved, rng)
            plan.owned_forwards.append(f"-R {port}:127.0.0.1:{local_port}")
            plan.owned_env.update(dict.fromkeys(names, str(port)))
            log.info(
                "Auth hook '%s': hosted session forwards remote:%d -> local:%d",
                hook_name, port, local_port,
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
