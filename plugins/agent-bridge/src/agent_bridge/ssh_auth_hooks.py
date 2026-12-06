"""Resolve SSH auth hooks into reverse forwards and launch environment.

Every live hook's ``-R remote_port:127.0.0.1:local_port`` forward rides the
bridge's shared SSH connection (its ControlMaster), which the bridge
re-establishes after a restart, re-requesting the forwards. Hook environment
has the lowest precedence: the target's explicit env wins, and a later hook
wins over an earlier one for a shared key.

A hosted launch (a Session-Host-owned SSH client) is a separate connection
whose remote command outlives the bridge, so that command must not need to
change. Three things differ for it (see :class:`Hosted`):

* The credential relay's remote port is the session's pinned port, while the
  local end follows the relay's live port, so a relay restart onto a new local
  port only changes the re-requested forward. Other hooks keep their declared
  ports, exactly as in a classic launch.
* The environment is computed here without being merged into the persisted
  target. On a Windows receiver keys compare case-insensitively. A key
  advertises a hook's port only if both the hook's value and the effective
  value name it. A live hook whose advertisement is overridden with another
  port (by the explicit env or a later hook) is refused at ``TARGET_AUTH_ENV``
  rather than left unadvertised; a skipped (dead) hook's advertisement is left
  out of the hosted command. An explicit relay value equal to the pinned port
  is the hook's own advertisement (a classic session persisted it), not an
  override.
* The hosted client itself carries no forwards.

Obligations of the hosted launch owner (the SSH Session Host wiring): pin the
relay port once per session (:func:`relay_port` at first launch, or a classic
record's persisted ``LC_GIT_CREDENTIAL_RELAY`` value), persist it with the
session and pass it on every launch, reattach and resume; after the shared
connection reconnects (a bridge restart), re-request the forwards of every
retained hosted session on that host with the relay's live local port.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .connect import ConnectError, ConnectStage, ConnectTracker

log = logging.getLogger("agent-bridge")

# Auth hook that reverse-forwards the credential relay over SSH. Its port is
# sourced from the daemon's *live* relay (get_live_relay_port) rather than a
# static machines.yaml value, so the relay's actually-bound port is honored and
# machines.yaml need not hardcode the port per machine.
RELAY_HOOK_NAME = "git-credential-relay"


@dataclass(frozen=True)
class Hosted:
    """A hosted launch: the target's explicit env, receiver OS and relay pin."""

    explicit_env: Mapping[str, str]
    windows: bool = False
    relay_remote_port: int | None = None

    def __post_init__(self) -> None:
        port = self.relay_remote_port
        if port is not None and not 0 < port < 65536:
            raise ValueError(f"relay remote port out of range: {port}")


@dataclass
class AuthHookPlan:
    """Forwards for the shared SSH connection, and environment.

    ``env`` is the hook environment (lowest precedence) for a classic launch,
    and the complete remote-command environment for a hosted one.
    """

    forwards: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)


def relay_port(hooks: Iterable[Mapping[str, Any]]) -> int | None:
    """The credential relay's effective local port among resolved ``hooks``."""
    for hook in hooks:
        if hook.get("name") == RELAY_HOOK_NAME and hook.get("local_port"):
            return int(hook["local_port"])
    return None


def plan_auth_hooks(
    hooks: Iterable[Mapping[str, Any]],
    *,
    host: str,
    tracker: ConnectTracker,
    port_alive: Callable[[int], bool],
    hosted: Hosted | None = None,
) -> AuthHookPlan:
    """Resolve ``hooks`` (stage TARGET_AUTH_ENV) into forwards and env.

    ``hooks`` are already resolved to the live relay port. A dead hook (local
    port not listening) gets no forward and fails the stage without stopping
    the launch, as before. With ``hosted`` the module's hosted rules apply.
    """
    tracker.started(ConnectStage.TARGET_AUTH_ENV, f"host={host}")
    plan = AuthHookPlan()
    resolved: list[tuple[Mapping[str, Any], Any, bool]] = []
    dead_ports: list[int] = []
    for hook in hooks:
        local_port = hook.get("local_port", 0)
        remote_port = hook.get("remote_port") or local_port
        hook_name = hook.get("name", "unknown")
        hook_env = dict(hook.get("env") or {})
        if hosted is not None and hook_name == RELAY_HOOK_NAME and local_port:
            pin = hosted.relay_remote_port or remote_port
            hook_env = {
                k: str(pin) if str(v) == str(remote_port) else v for k, v in hook_env.items()
            }
            remote_port = pin
        alive = True
        if local_port:
            alive = port_alive(local_port)
            if not alive:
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
        if hook_env:
            plan.env.update(hook_env)
            log.info(
                "Auth hook '%s': injecting env vars: %s",
                hook_name, list(hook_env.keys()),
            )
        if hosted is not None:
            resolved.append(({**hook, "env": hook_env}, remote_port, alive))
    if hosted is not None:
        plan.env = _hosted_env(resolved, plan.env, hosted, tracker)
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


def _hosted_env(
    resolved: list[tuple[Mapping[str, Any], Any, bool]],
    hook_env: Mapping[str, str],
    hosted: Hosted,
    tracker: ConnectTracker,
) -> dict[str, str]:
    def norm(key: str) -> str:
        return key.upper() if hosted.windows else key

    merged: dict[str, tuple[str, str]] = {}
    for env in (hook_env, hosted.explicit_env):
        for key, value in env.items():
            merged[norm(key)] = (key, str(value))
    stray: list[str] = []
    advertised: set[str] = set()
    omit: set[str] = set()
    for hook, port, alive in resolved:
        keys = {norm(k) for k, v in hook["env"].items() if port and str(v) == str(port)}
        if alive:
            stray += [
                f"{merged[k][0]} (hook '{hook.get('name', 'unknown')}', port {port})"
                for k in sorted(keys) if merged[k][1] != str(port)
            ]
            advertised |= keys
        else:
            omit |= {k for k in keys if merged[k][1] == str(port)}
    if stray:
        msg = (
            f"auth hook env {stray} is overridden with another port; a hosted SSH "
            "session would leave its forward unadvertised"
        )
        tracker.failed(ConnectStage.TARGET_AUTH_ENV, msg, retryable=False)
        raise ConnectError(ConnectStage.TARGET_AUTH_ENV, msg, retryable=False)
    omit -= advertised
    return {key: value for nk, (key, value) in merged.items() if nk not in omit}
