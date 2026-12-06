"""Resolve SSH auth hooks into reverse forwards and environment for a launch.

The SSH connection (its ControlMaster) carries each live hook's declared
``-R remote_port:127.0.0.1:local_port`` forward. A Session-Host-hosted SSH
client must outlive that connection, so it cannot share those listeners: it
owns one forward per live hook on a session port of its own and rewrites the
hook environment that names the declared port, which is how the far side
(for example the git credential helper reading ``LC_GIT_CREDENTIAL_RELAY``)
finds the listener.

Rules for a hosted (``own_forwards``) plan:

* Environment precedence is unchanged: the target's explicit env wins over
  hook env, and a later hook wins over an earlier one for a shared key. Only a
  key whose *effective* value still names its hook's declared port is
  rewritten to the session port; an explicit value pointing elsewhere is kept,
  never redirected. A live hook left with no such key cannot tell the far side
  where its listener is, so the launch is refused at ``TARGET_AUTH_ENV``.
* Every hook's declared ports, dead hooks included, are reserved before any
  session port is drawn, and a skipped (dead) hook's advertisement is left out
  of the hosted command. Running out of session ports is a refusal, not a wait.
* Another hosted client may already hold a drawn port on the same server.
  :func:`bind_owned_forwards` confirms the binds and redraws collisions a
  bounded number of times; :func:`failed_forward_ports` reads OpenSSH's report.
* The forward targets the hook's local port as of launch. The credential relay
  can rebind elsewhere when the daemon restarts, so :func:`serve_port_alias`
  keeps a stable loopback endpoint on the pinned port that follows the live
  one, without restarting the remote command.

Obligations of the hosted launch owner (the SSH Session Host wiring): pass the
ports of its other retained sessions on the server as ``exclude_ports``,
launch through :func:`bind_owned_forwards`, retain each plan's
:attr:`AuthHookPlan.owned` with the session, and on launch, reattach and relay
restart serve an alias on every pinned local port that no longer matches the
hook's live port (a pinned port it cannot bind is reported as a broken auth
route for that session, not ignored).
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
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
BIND_ATTEMPTS = 3

# OpenSSH: "Error: ..." (fatal under ExitOnForwardFailure) or "Warning: ...".
_FORWARD_FAILED = re.compile(r"remote port forwarding failed for listen port (\d+)")


@dataclass(frozen=True)
class OwnedForward:
    """One hosted session's forward: far-side ``port`` to ``local_port``."""

    hook: str
    port: int
    local_port: int
    keys: tuple[str, ...]

    @property
    def spec(self) -> str:
        return f"-R {self.port}:127.0.0.1:{self.local_port}"


@dataclass
class AuthHookPlan:
    """Forwards and environment derived from a target's auth hooks."""

    forwards: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    owned: list[OwnedForward] = field(default_factory=list)
    omit_env: set[str] = field(default_factory=set)

    @property
    def owned_forwards(self) -> list[str]:
        return [forward.spec for forward in self.owned]

    @property
    def owned_env(self) -> dict[str, str]:
        return {key: str(forward.port) for forward in self.owned for key in forward.keys}

    def hosted_env(self, env: Mapping[str, str]) -> dict[str, str]:
        """``env`` for the hosted command: skipped advertisements out, session ports in."""
        return {k: v for k, v in env.items() if k not in self.omit_env} | self.owned_env


def _refuse(tracker: ConnectTracker, msg: str) -> ConnectError:
    tracker.failed(ConnectStage.TARGET_AUTH_ENV, msg, retryable=False)
    return ConnectError(ConnectStage.TARGET_AUTH_ENV, msg, retryable=False)


def _declared(hook: Mapping[str, Any]) -> int:
    return int(hook.get("remote_port") or hook.get("local_port", 0))


def plan_auth_hooks(
    hooks: Iterable[Mapping[str, Any]],
    *,
    host: str,
    tracker: ConnectTracker,
    port_alive: Callable[[int], bool],
    own_forwards: bool = False,
    explicit_env: Mapping[str, str] | None = None,
    exclude_ports: Iterable[int] = (),
    rng: random.Random | None = None,
) -> AuthHookPlan:
    """Resolve ``hooks`` (stage TARGET_AUTH_ENV) into forwards and env.

    ``forwards`` and ``env`` are the declared wiring for the SSH connection.
    With ``own_forwards``, each live hook also gets a session-owned forward
    (``owned``) on a distinct, unreserved port from :data:`SESSION_PORT_RANGE`
    that is not in ``exclude_ports``, following the module's rules against
    ``explicit_env`` (the target's own env, which outranks hook env).
    """
    tracker.started(ConnectStage.TARGET_AUTH_ENV, f"host={host}")
    plan = AuthHookPlan()
    hooks = list(hooks)
    live: list[int] = []
    dead: list[int] = []
    source: dict[str, int] = {}
    for index, hook in enumerate(hooks):
        local_port = hook.get("local_port", 0)
        remote_port = hook.get("remote_port") or local_port
        hook_name = hook.get("name", "unknown")
        hook_env = hook.get("env", {})
        if local_port:
            if not port_alive(local_port):
                dead.append(index)
                log.warning(
                    "Auth hook '%s': local port %d is not listening -- "
                    "skipping port forward (auth may not work on remote)",
                    hook_name, local_port,
                )
            else:
                plan.forwards.append(f"-R {remote_port}:127.0.0.1:{local_port}")
                live.append(index)
                log.info(
                    "Auth hook '%s': forwarding remote:%d -> local:%d",
                    hook_name, remote_port, local_port,
                )
        if hook_env:
            plan.env.update(hook_env)
            source.update(dict.fromkeys(hook_env, index))
            log.info(
                "Auth hook '%s': injecting env vars: %s",
                hook_name, list(hook_env.keys()),
            )
    if own_forwards:
        _own_forwards(
            plan, hooks, live, dead, source, explicit_env or {}, exclude_ports,
            rng or random.SystemRandom(), tracker,
        )
    if dead:
        tracker.failed(
            ConnectStage.TARGET_AUTH_ENV,
            "auth relay local port(s) not listening: "
            f"{[hooks[i].get('local_port') for i in dead]}",
            retryable=False,
        )
    else:
        tracker.reached(
            ConnectStage.TARGET_AUTH_ENV,
            f"forwards={len(plan.forwards)} env={list(plan.env.keys())}",
        )
    return plan


def _own_forwards(
    plan: AuthHookPlan,
    hooks: list[Mapping[str, Any]],
    live: list[int],
    dead: list[int],
    source: Mapping[str, int],
    explicit: Mapping[str, str],
    exclude_ports: Iterable[int],
    rng: random.Random,
    tracker: ConnectTracker,
) -> None:
    def advertising(index: int) -> list[str]:
        port = str(_declared(hooks[index]))
        return [
            key for key in hooks[index].get("env", {})
            if source.get(key) == index and str(explicit.get(key, plan.env[key])) == port
        ]

    keys: dict[int, list[str]] = {}
    for index in live:
        hook = hooks[index]
        keys[index] = advertising(index)
        if keys[index]:
            continue
        name, port = hook.get("name", "unknown"), _declared(hook)
        named = [k for k, v in hook.get("env", {}).items() if str(v) == str(port)]
        if not named:
            raise _refuse(tracker, (
                f"Auth hook '{name}' forwards remote port {port}, but none of its "
                "env values names that port; a hosted SSH session owns its "
                "forward on its own port and cannot tell the far side where it is"
            ))
        owners = sorted({
            "the session's explicit env" if k in explicit and str(explicit[k]) != str(port)
            else f"auth hook '{hooks[source[k]].get('name', 'unknown')}'"
            for k in named
        })
        raise _refuse(tracker, (
            f"Auth hook '{name}' advertises remote port {port} through "
            f"{sorted(named)}, but {' and '.join(owners)} overrides it; a hosted "
            "SSH session would leave its forward unadvertised"
        ))
    for index in dead:
        plan.omit_env.update(advertising(index))

    reserved = {p for hook in hooks for p in (_declared(hook), hook.get("local_port", 0))}
    reserved.update(exclude_ports)
    free = [port for port in SESSION_PORT_RANGE if port not in reserved]
    if len(free) < len(live):
        raise _refuse(tracker, (
            f"no free session port for {len(live)} auth hook forward(s): "
            f"{len(free)} of {len(SESSION_PORT_RANGE)} unreserved"
        ))
    for index, port in zip(live, rng.sample(free, len(live)), strict=True):
        hook = hooks[index]
        owned = OwnedForward(
            hook.get("name", "unknown"), port, int(hook["local_port"]), tuple(keys[index]),
        )
        plan.owned.append(owned)
        log.info(
            "Auth hook '%s': hosted session forwards remote:%d -> local:%d",
            owned.hook, port, owned.local_port,
        )


def failed_forward_ports(stderr: str) -> set[int]:
    """Far-side ports OpenSSH reported it could not listen on in ``stderr``."""
    return {int(port) for port in _FORWARD_FAILED.findall(stderr)}


async def bind_owned_forwards(
    plan: Callable[[frozenset[int]], AuthHookPlan],
    launch: Callable[[AuthHookPlan], Awaitable[set[int]]],
    *,
    tracker: ConnectTracker,
    attempts: int = BIND_ATTEMPTS,
) -> AuthHookPlan:
    """Launch with owned forwards whose binds are confirmed, redrawing collisions.

    ``plan(excluded)`` builds a plan avoiding ``excluded`` (pass it to
    :func:`plan_auth_hooks` as ``exclude_ports``). ``launch(plan)`` starts the
    client and returns the far-side ports it reported it could not bind (see
    :func:`failed_forward_ports`) up to its first ACP response: OpenSSH reads
    the forward replies before the session's output, so a clean first response
    confirms them. On a collision ``launch`` has already ended that client.
    A failure on a port the plan does not own (a profile's best-effort forward)
    does not count. After ``attempts`` collisions the launch is refused.
    """
    excluded: set[int] = set()
    for attempt in range(1, attempts + 1):
        current = plan(frozenset(excluded))
        collided = await launch(current) & {forward.port for forward in current.owned}
        if not collided:
            return current
        excluded |= collided
        log.warning(
            "Hosted auth forward port(s) %s already held on the far side "
            "(attempt %d/%d); redrawing", sorted(collided), attempt, attempts,
        )
    raise _refuse(tracker, (
        f"hosted auth forwards collided on {attempts} attempts "
        f"(far-side ports {sorted(excluded)} already held)"
    ))


async def serve_port_alias(port: int, live_port: Callable[[], int | None]) -> asyncio.Server:
    """Listen on loopback ``port`` and splice each connection to ``live_port()``.

    A hosted forward pins its local port at launch; this keeps that endpoint
    reachable when the service behind it (the credential relay) rebinds
    elsewhere. The live port is resolved per connection, so later moves need
    no restart either. A connection is closed when no live port is known or it
    cannot be reached. Binding fails (``OSError``) if ``port`` is held.
    """

    async def splice(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        target = live_port()
        upstream = None
        if target and target != port:
            try:
                upstream = await asyncio.open_connection("127.0.0.1", target)
            except OSError:
                log.warning("Auth port alias %d: live port %d unreachable", port, target)
        if upstream is None:
            writer.close()
            return
        up_reader, up_writer = upstream

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while chunk := await src.read(65536):
                    dst.write(chunk)
                    await dst.drain()
                if dst.can_write_eof():
                    dst.write_eof()
            except OSError:
                writer.close()
                up_writer.close()

        try:
            await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))
        finally:
            writer.close()
            up_writer.close()

    return await asyncio.start_server(splice, host="127.0.0.1", port=port)
