"""The **Spawner seam** -- the one per-boundary abstraction of the unified
remote-runner design (see the effort's "one Session Host, two seams, one client").

Every "own copilot in a process we don't directly hold" case -- **local**,
**elevated**, **machine-mesh SSH**, **CodeSpace** -- runs the *same* Session Host
component and is driven by the *same* frontend client. The only per-boundary
difference is captured here:

* **how the Host is bootstrapped** on the far side (this module's ``spawn``), and
* **how a local TCP port is made to point at it** (the ``refresh_endpoint``
  closure on the returned :class:`SpawnedHost`).

Because a port-forward makes a remote endpoint look local, the frontend **always**
dials ``127.0.0.1:<local_port>`` and speaks the seq/ack protocol -- there is no
per-boundary transport in the ACP hot path. ``refresh_endpoint`` is what the
liveness-driven reattach driver calls on ``disconnected`` before it redials: a
no-op for a local Host, a re-establish-the-forward for SSH / CodeSpace.

Phase P2a ships this seam with the **local** implementation only (a refactor of
the shipped ``launch_session_host`` path) plus the connect-auth **nonce**;
``ElevatedSpawner`` / ``SshSpawner`` / ``CodeSpaceSpawner`` are additive later
slices that reuse this exact interface.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from agent_procutil import no_window_flags
from remote_login_shell import wrap_login_shell

from ..committed_cleanup import settle_held
from .launcher import launch_session_host as launch_session_host
from .local_spawner import LocalSpawner as LocalSpawner
from .remote_stop import parse_stop_verdict, remote_stop_command

if TYPE_CHECKING:
    from .host_index import HostRecord

log = logging.getLogger("agent-bridge.session-host.spawner")


class RemoteHostDeadError(RuntimeError):
    """The far side authoritatively reports that a recorded Host is dead."""


class RemoteSpawnCleanupPendingError(RuntimeError):
    """A launched far-side Host could not be confirmed dead after failure."""


class LaunchInterrupted(asyncio.CancelledError):
    """A cancellation a local spawn held until its launch ended.

    ``spawned`` is the Host it started (``None`` when the launch failed),
    so the caller that owes its cleanup still receives it.
    """

    def __init__(self, spawned: Any = None) -> None:
        super().__init__()
        self.spawned = spawned


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def _resolve_provision_command(codespace: str = "", phase: str = "all") -> str | None:
    """Resolve the CodeSpace provision command.

    Process-boundary **only** (#1643): shell out to the ``agent-codespaces``
    binstub (``provision-command``) so the command comes from agent-codespaces'
    **own** venv -- a fix there reaches the dispatch path with **no agent-bridge
    redeploy** (retires the #733 class); no in-process import fallback. With
    ``codespace`` set, ``--codespace <name>`` also carries the adopted repo's
    provision hooks (#5441); an older agent-codespaces rejects that flag, so
    fall back to the bare command and never lose the relay-helper redeploy.
    Returns ``None`` when unavailable (the caller skips the best-effort step).
    """
    import shutil
    import subprocess

    binstub = shutil.which("agent-codespaces")  # marketplace-isolation: allow provider-management
    if not binstub:
        log.debug("agent-codespaces binstub absent -- skipping provision on dispatch")
        return None
    attempts = [["provision-command", "--codespace", codespace]] if codespace and phase != "helpers" else []
    if phase == "hooks":
        attempts = [[*argv, "--phase", "hooks"] for argv in attempts]
    else:
        attempts.append(["provision-command"])
    for argv in attempts:
        try:
            r = subprocess.run(
                [binstub, *argv], capture_output=True, text=True, timeout=15,
                creationflags=no_window_flags(),
            )
        except Exception:
            log.debug("agent-codespaces %s CLI failed", argv, exc_info=True)
            continue
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout
        log.log(logging.WARNING if phase == "hooks" else logging.DEBUG,
                "agent-codespaces %s exited %s; provisioning phase was not executed", argv, r.returncode)
    return None


@dataclass
class SpawnedHost:
    """A launched Session Host + everything the frontend needs to reach it.

    ``local_port`` is always a loopback port on *this* machine (directly bound
    for a local/elevated Host, or the near end of a forward for a remote one).
    ``nonce`` is the connect-auth token to present on ATTACH. ``refresh_endpoint``
    re-establishes the local port before a reattach redial (no-op for local).
    ``endpoint`` is the durable, JSON-serializable descriptor a restarted
    frontend uses to re-forward from :class:`~..session_host.host_index.HostIndex`
    alone (no live Spawner needed) -- empty for a local Host whose port never
    moves. ``forward`` retains a live ``-L`` process so it is not GC'd. ``relay``
    retains any dedicated credential-relay ``-R`` supervisors for teardown with
    the Host/child lifetime. ``runtime_identity`` pins the container or
    CodeSpace the launch ran in, read before the launch and again after
    readiness; it is empty when either read failed or the two differ.
    ``v2`` is the durable ``live`` record of a far-side v2 launch, which
    :mod:`.far_side_launch` journalled itself; ``None`` for v1.
    """

    local_port: int
    host_pid: int
    child_pid: int
    protocol_version: int
    boundary: str = "local"
    nonce: str = ""
    state_file: str = ""
    proc: Any = None
    endpoint: dict[str, Any] = field(default_factory=dict)
    forward: Any = None
    relay: Any = None
    runtime_identity: dict[str, Any] = field(default_factory=dict)
    v2: Any = None
    _refresh: Callable[[], Awaitable[None]] | None = None

    async def refresh_endpoint(self) -> None:
        """Re-point ``local_port`` at the Host before a reattach redial.

        No-op for a same-machine (local/elevated) Host whose port never moves;
        for a forwarded (SSH/CodeSpace) Host this re-establishes the ``-L``
        forward after a transport drop.
        """
        if self._refresh is not None:
            await self._refresh()

    async def aclose(self) -> None:
        """Stop every relay, then the forward, each to its end.

        A cancellation is re-raised once, after every stop settles.
        """
        stops = [relay.stop for relay in _as_list(self.relay)]
        if self.forward is not None:
            stops.append(self.forward.cancel)
        if await settle_held(stops, "Session Host forward cleanup"):
            raise asyncio.CancelledError


@runtime_checkable
class HostSpawner(Protocol):
    """Bootstraps a Session Host across one boundary and returns how to reach it.

    Implementations differ only in *where* the Host runs and *how* a local port
    is wired to it; the frontend client that drives the returned host is the same
    for all of them.
    """

    boundary: str

    async def spawn(
        self,
        child_argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        session_id: str = "",
    ) -> SpawnedHost:
        ...


def new_nonce() -> str:
    """A fresh connect-auth nonce (URL-safe, 32 hex chars)."""
    return secrets.token_hex(16)


def _safe_session_id(session_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "session")[:48]


# Env var carrying the connect-auth nonce to the remote host process (kept off
# the command line so it does not leak to ``ps``). Mirrors launcher._NONCE_ENV.
_NONCE_ENV = "AGENT_BRIDGE_SESSION_HOST_NONCE"


@runtime_checkable
class RemoteTransport(Protocol):
    """Far-side operations a remote (CodeSpace / mesh) Spawner needs.

    A concrete transport knows how to move a file to the far side, run a shell
    command there, and describe the SSH config a local ``-L`` forward should use
    to reach it. Everything boundary-specific (``gh codespace cp`` vs ``scp``,
    ``agent-codespaces ssh`` vs ssh-manager exec) lives behind this seam; the
    Spawner orchestration below is transport-agnostic.
    """

    boundary: str

    async def push_file(self, local_path: str, remote_path: str) -> None:
        """Copy a local file to ``remote_path`` on the far side."""
        ...

    async def path_exists(self, remote_path: str) -> bool:
        """True if ``remote_path`` already exists on the far side."""
        ...

    async def run(
        self, command: str, *, timeout: float = 60.0, input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        """Run a shell command on the far side; return ``(rc, stdout, stderr)``.

        ``input_bytes``, when given, is the command's whole stdin.
        """
        ...

    def ssh_config(self) -> Any:
        """The :class:`ssh_manager.SSHConfig` a ``-L`` forward should dial."""
        ...


def build_remote_launch(
    bundle_remote: str,
    state_remote: str,
    log_remote: str,
    child_argv: list[str],
    *,
    nonce: str = "",
    cwd: str | None = None,
    session_id: str = "",
    host_version: str = "",
    reverse_forwards: list[str] | None = None,
    unexpected_reap_seconds: float = 60.0,
    active_reap_seconds: float = 0.0,
    policy_context: str | None = None,
) -> str:
    """Assemble the far-side bash command that launches a survivable Host.

    ``setsid nohup … </dev/null &`` detaches the Host from the launch SSH channel
    so it **outlives the channel closing** (the POSIX survival seam, validated in
    the #145 live proof), while ``PR_SET_PDEATHSIG`` inside the Host still ties
    the copilot child's life to the Host. The nonce rides in via the env (off the
    command line). Fresh hosts use ACP lifetime: disconnect is not a stop
    request, and unqualified idle evidence cannot expire the child. The reap
    options remain accepted by the core but apply only to legacy lifetime.
    Paths are POSIX (the far side is Linux).
    """
    import posixpath
    from .authority_retirement import clear_authority_command

    state_dir = posixpath.dirname(state_remote)
    dirs = sorted({
        posixpath.dirname(p)
        for p in (state_remote, log_remote)
        if posixpath.dirname(p)
    })
    prep = ""
    if dirs:
        prep = (
            "mkdir -p "
            + " ".join(shlex.quote(d) for d in dirs)
            + " || exit 1; "
        )
    if state_dir:
        prep += f"chmod 700 {shlex.quote(state_dir)} || exit 1; "
        prep += f"{clear_authority_command(state_remote)} || exit 1; "
    host_cmd = (
        f"python3 -I -S {shlex.quote(bundle_remote)} --port 0 "
        "--mode headless --backend native-acp --lifetime-policy acp "
        f"--state-file {shlex.quote(state_remote)} "
        f"--unexpected-reap-seconds {unexpected_reap_seconds} "
        f"--active-reap-seconds {active_reap_seconds} "
    )
    if session_id:
        host_cmd += f"--session-id {shlex.quote(session_id)} "
    if host_version:
        host_cmd += f"--host-version {shlex.quote(host_version)} "
    for spec in reverse_forwards or []:
        host_cmd += f"--reverse-forward {shlex.quote(spec)} "
    if cwd:
        host_cmd += f"--cwd {shlex.quote(cwd)} "
    if policy_context is not None:
        host_cmd += f"--repository-policy-context {shlex.quote(policy_context)} "
    host_cmd += "-- " + " ".join(shlex.quote(a) for a in child_argv)
    env_prefix = f"{_NONCE_ENV}={shlex.quote(nonce)} " if nonce else ""
    launch = (
        f"{env_prefix}setsid nohup {host_cmd} "
        f"</dev/null >{shlex.quote(log_remote)} 2>&1 & echo launched"
    )
    return wrap_login_shell(prep + launch)


class CodeSpaceSpawner:
    """Bootstrap a survivable Session Host on the far side of a remote boundary.

    Ships the content-hashed host bundle (cache-hit skips re-shipping), launches
    it detached on the far side, reads back the remote port from the Host's state
    file, and stands up an ``ssh -N -L`` forward so the frontend dials
    ``127.0.0.1:<local_port>`` exactly as for a local Host. ``refresh_endpoint``
    re-establishes the forward after a transport drop; ``endpoint`` captures how
    to rebuild it from the host index alone after a frontend restart.

    Boundary-agnostic given a :class:`RemoteTransport`; named for its first
    consumer (CodeSpaces). The mesh ``SshSpawner`` is the same class with an
    ssh-manager-backed transport.
    """

    def __init__(
        self,
        transport: RemoteTransport,
        *,
        remote_dir: str = "/tmp/agent-bridge",  # noqa: S108 -- remote CS path, not a local temp
        reverse_forwards: list[str] | None = None,
        ready_timeout: float = 90.0,
        launch_timeout: float = 60.0,
        unexpected_reap_seconds: float = 60.0,
        active_reap_seconds: float = 0.0,
        require_relay_ready: bool = False,
        relay_ready_timeout: float | None = None,
        provision_prelude: str = "",
        far_side_protocol: int = 1,
        journal: Any = None,
    ) -> None:
        self._transport = transport
        self.boundary = getattr(transport, "boundary", "codespace")
        self._remote_dir = remote_dir.rstrip("/")
        self._reverse_forwards = list(reverse_forwards or [])
        self._ready_timeout = ready_timeout
        self._launch_timeout = launch_timeout
        self._unexpected_reap_seconds = unexpected_reap_seconds
        self._active_reap_seconds = active_reap_seconds
        self._require_relay_ready = require_relay_ready
        self._relay_ready_timeout = (
            ready_timeout if relay_ready_timeout is None else relay_ready_timeout
        )
        self.prepare_child: Callable[[list[str]], Awaitable[list[str]]] | None = None
        self.provision_prelude = provision_prelude
        # A v2 launch journals itself, so it needs the bridge's Host index.
        self._far_side_protocol = far_side_protocol
        self._journal = journal

    @property
    def transport(self) -> RemoteTransport:
        """Remote execution seam used by shared pre-launch policy."""
        return self._transport

    async def _run_provision(self, command: str | None, *, prelude: str | None = None) -> None:
        if not command:
            return
        script = f"bash -lc {shlex.quote(prelude + command)}" if prelude is not None else command
        try:
            run = getattr(self._transport, "run_script", self._transport.run)
            rc, _out, error = await run(script, timeout=30.0)
            if rc:
                log.warning("CodeSpace provision exited %s: %s", rc, (error or "").strip())
        except Exception:
            log.warning("CodeSpace provision failed (dispatch path)", exc_info=True)

    async def spawn(
        self,
        child_argv: list[str],
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        session_id: str = "",
    ) -> SpawnedHost:
        preparation_relays: list[Any] = []
        try:
            return await self._spawn(
                child_argv, cwd=cwd, env=env, session_id=session_id,
                preparation_relays=preparation_relays,
            )
        except BaseException as exc:
            stops = [relay.stop for relay in preparation_relays]
            if await settle_held(stops, "relay cleanup") and isinstance(exc, Exception):
                raise asyncio.CancelledError from exc
            raise

    async def _spawn(
        self, child_argv: list[str], *, cwd: str | None, env: dict[str, str] | None,
        session_id: str, preparation_relays: list[Any],
    ) -> SpawnedHost:
        from ssh_manager import LocalForward

        from .. import __version__
        from agent_remote_driver.session_host import protocol as proto
        from agent_remote_driver.session_host.bundle import build_session_host_bundle
        from ..portable_policy import selected_context
        from .endpoints import (
            CredentialRelayReadinessError,
            endpoint_from_ssh_config,
            relay_forwards_from_ssh_config,
            relay_ports_from_reverse_forwards,
            wait_for_relay_serving,
        )

        policy_context = await asyncio.to_thread(selected_context)
        nonce = new_nonce()
        bundle_path, _sha = await asyncio.to_thread(build_session_host_bundle)
        remote_bundle = f"{self._remote_dir}/{bundle_path.name}"
        # Cache by content hash: only ship when the far side lacks this bundle.
        if not await self._transport.path_exists(remote_bundle):
            await self._transport.push_file(str(bundle_path), remote_bundle)

        # Select support from the actual receiving artifact before provisioning
        # or launching a child, not from the controller's package version.
        preflight = f"python3 -I -S {shlex.quote(remote_bundle)} --support-json"
        preflight_rc, preflight_out, preflight_err = await self._transport.run(
            preflight, timeout=30.0,
        )
        if preflight_rc != 0:
            raise RuntimeError(
                "remote Session Host bundle preflight failed "
                f"(rc={preflight_rc}): {preflight_err or preflight_out}"
            )
        try:
            support = json.loads(preflight_out)
        except (ValueError, TypeError):
            support = None
        if not (
            isinstance(support, dict)
            and support.get("contract") == "agent-remote-driver.session-host"
            and type(support.get("version")) is int and support["version"] == 1
            and type(support.get("protocol_version")) is int
            and support["protocol_version"] == proto.PROTOCOL_VERSION
            and all(
                isinstance(support.get(key), list) and value in support[key]
                for key, value in (
                    ("modes", "headless"), ("headless_backends", "native-acp"),
                    ("transports", "tcp-frame"), ("lifetime_policies", "acp"),
                )
            )
        ):
            raise RuntimeError("remote Session Host bundle lacks required native ACP support")

        # Deploy helpers without running checkout-creating hooks before auth.
        hooks = None
        if self.boundary == "codespace":
            name = getattr(self._transport, "codespace_name", "") or ""
            await self._run_provision(await asyncio.to_thread(
                _resolve_provision_command, name, "helpers",
            ))
            hooks = await asyncio.to_thread(
                _resolve_provision_command, name, "hooks",
            )

        safe_sid = _safe_session_id(session_id)
        ts = int(time.time() * 1000)
        state_remote = await self._authority_path(session_id)
        log_remote = f"{self._remote_dir}/host-{safe_sid}-{ts}.log"
        reverse = list(self._reverse_forwards)
        get_reverse = getattr(self._transport, "reverse_forwards", None)
        if callable(get_reverse):
            reverse += list(get_reverse() or [])

        if callable(ensure_route := getattr(self._transport, "ensure_route", None)):
            await ensure_route()
        config = self._transport.ssh_config()
        from ..relay_state import get_live_relay_port
        relays = relay_forwards_from_ssh_config(
            config, reverse, serving_probe_for_port=self._serving_probe_for_port,
            host_port_resolver=lambda: get_live_relay_port() or 0,
            reconnect_gate=getattr(self._transport, "reconnect_allowed", None), config_provider=self._transport.ssh_config,
        )
        relay_ports = relay_ports_from_reverse_forwards(reverse)
        if self.prepare_child is not None or hooks:
            for relay, relay_port in zip(relays, relay_ports, strict=True):
                preparation_relays.append(relay)
                await relay.start()
                await wait_for_relay_serving(
                    self._serving_probe_for_port(relay_port, fail_open=False),
                    timeout=self._ready_timeout,
                )
        await self._run_provision(hooks, prelude=self.provision_prelude)
        if self.prepare_child is not None:
            # Keep the caller's argv reference current for durable host records.
            child_argv[:] = await self.prepare_child(list(child_argv))

        from .far_side_launch import resolve_far_side_protocol, spawn_v2

        if self._journal is not None and resolve_far_side_protocol(
            self._far_side_protocol, os.environ, support, self.boundary,
        ) == 2:
            return await spawn_v2(
                self._transport, self._journal, remote_bundle, child_argv,
                boundary=self.boundary, cwd=cwd, session_id=session_id,
                policy_context=policy_context, config=config, reverse=reverse,
                relays=relays, relay_ports=relay_ports,
                preparation_relays=preparation_relays,
                runtime_identity=self._runtime_identity,
                relay_probe=self._serving_probe_for_port if self._require_relay_ready else None,
                relay_ready_timeout=self._relay_ready_timeout,
            )

        launch = build_remote_launch(
            remote_bundle, state_remote, log_remote, child_argv,
            nonce=nonce, cwd=cwd, session_id=session_id,
            host_version=__version__, reverse_forwards=reverse,
            unexpected_reap_seconds=self._unexpected_reap_seconds,
            active_reap_seconds=self._active_reap_seconds,
            policy_context=policy_context,
        )
        identity = await self._runtime_identity()
        try:
            rc, out, err = await self._transport.run(
                launch, timeout=self._launch_timeout,
            )
            if rc != 0:
                raise RuntimeError(
                    f"remote Session Host launch failed (rc={rc}): {err or out}"
                )
            state = await self._poll_state(
                state_remote,
                log_remote,
                session_id=session_id,
                nonce=nonce,
            )
            if identity and identity != await self._runtime_identity():
                identity = {}  # the venue changed across the launch: pin nothing
        except BaseException as exc:
            await self._require_remote_cleanup(state_remote, session_id, nonce, exc)
            raise
        remote_port = int(state["port"])
        host_pid = int(state["pid"])
        child_pid = int(state["child_pid"])
        protocol_version = int(state.get("protocol_version", proto.PROTOCOL_VERSION))

        # Transport reverse-forwards (the credential relay) get dedicated supervisors so a
        # detached Host keeps a relay; a CodeSpace one never reconnects to a stopped box.
        forward = LocalForward(config, remote_port)
        try:
            local_port = await forward.establish()
        except BaseException as exc:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await forward.cancel()
            await self._require_remote_cleanup(state_remote, session_id, nonce, exc)
            raise
        started_relays: list[Any] = []
        for relay, relay_port in zip(relays, relay_ports, strict=True):
            try:
                if relay not in preparation_relays:
                    await relay.start()
                if self._require_relay_ready:
                    try:
                        await wait_for_relay_serving(
                            self._serving_probe_for_port(
                                relay_port,
                                fail_open=False,
                            ),
                            timeout=self._relay_ready_timeout,
                        )
                    except Exception as exc:
                        raise CredentialRelayReadinessError(
                            "credential relay readiness probe failed for "
                            f"remote loopback port {relay_port}"
                        ) from exc
            except BaseException as exc:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await relay.stop()
                if self._require_relay_ready or isinstance(exc, asyncio.CancelledError):
                    for prior in started_relays:
                        with contextlib.suppress(Exception, asyncio.CancelledError):
                            await prior.stop()
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await forward.cancel()
                    await self._require_remote_cleanup(state_remote, session_id, nonce, exc)
                    if isinstance(exc, (CredentialRelayReadinessError, asyncio.CancelledError)):
                        raise
                    raise CredentialRelayReadinessError(
                        "credential relay reverse-forward failed before ACP "
                        f"startup for session {session_id}"
                    ) from exc
                log.warning(
                    "Credential relay supervisor failed to start for "
                    "session %s (boundary=%s); continuing auth-light",
                    session_id, self.boundary, exc_info=True,
                )
                continue
            started_relays.append(relay)

        extra: dict[str, Any] = {}
        get_extra = getattr(self._transport, "endpoint_extra", None)
        if callable(get_extra):
            extra = get_extra() or {}
        endpoint = endpoint_from_ssh_config(
            config, remote_port, local_port, kind=self.boundary,
            reverse_forwards=reverse, extra=extra,
        )

        async def _refresh() -> None:
            await forward.refresh()

        log.info(
            "CodeSpace Session Host up: session=%s boundary=%s "
            "local=127.0.0.1:%d -> remote:%d (host_pid=%s child_pid=%s)",
            session_id, self.boundary, local_port, remote_port,
            host_pid, child_pid,
        )
        return SpawnedHost(
            local_port=local_port,
            host_pid=host_pid,
            child_pid=child_pid,
            protocol_version=protocol_version,
            boundary=self.boundary,
            nonce=nonce,
            state_file=state_remote,
            endpoint=endpoint,
            forward=forward,
            relay=started_relays,
            runtime_identity=identity,
            _refresh=_refresh,
        )

    async def _runtime_identity(self) -> dict[str, Any]:
        """The transport's venue identity to pin, or ``{}`` when it has none."""
        read = getattr(self._transport, "runtime_identity", None)
        if not callable(read):
            return {}
        try:
            identity = await read()
        except Exception:  # noqa: BLE001 -- an unread identity is simply not pinned
            log.debug("runtime identity read failed", exc_info=True)
            return {}
        return dict(identity) if isinstance(identity, dict) else {}

    async def _require_remote_cleanup(
        self, state_remote: str, session_id: str, nonce: str, failure: BaseException,
    ) -> None:
        try:
            confirmed = await self._abort_remote_launch(state_remote, session_id, expected_nonce=nonce)
        except BaseException:
            confirmed = False
        if not confirmed:
            raise RemoteSpawnCleanupPendingError(
                f"remote Session Host launch failed and cleanup is inconclusive for "
                f"{session_id}; retaining target ownership"
            ) from failure

    async def _abort_remote_launch(
        self,
        state_remote: str,
        session_id: str,
        *, expected_nonce: str | None = None,
        pids: tuple[int, ...] = (),
    ) -> bool:
        """Stop a Host after post-launch setup fails, through the Host itself.

        True only when the far side proves the launch gone and its authority
        file retired (see :mod:`.remote_stop`); without the launch nonce
        nothing is asked to stop and the cleanup stays pending.
        """
        if not expected_nonce:
            log.warning(
                "Partial remote Session Host cleanup for %s has no launch nonce; "
                "retaining target ownership",
                session_id,
            )
            return False
        try:
            command = remote_stop_command(
                state_remote, session_id, expected_nonce,
                pids=pids, retire_authority=True,
            )
            rc, out, _err = await self._transport.run(command, timeout=30.0)
        except Exception as exc:
            log.warning(
                "Could not stop a partially launched remote Session Host for %s (%s)",
                session_id,
                type(exc).__name__,
            )
            return False
        verdict = parse_stop_verdict(rc, out)
        if not verdict.gone:
            log.warning(
                "Partial remote Session Host cleanup is pending for %s (%s)",
                session_id,
                verdict.reason,
            )
        return verdict.gone

    async def abort_spawned(
        self,
        spawned: SpawnedHost,
        session_id: str,
    ) -> bool:
        """Stop one launched remote Host and retire its authority record.

        A v2 launch has no v1 authority record and is never stopped by pid:
        it stays journalled until a verified stop releases it, so this
        confirms nothing (``False``) and its caller keeps the session's
        targets.
        """
        if spawned.v2 is not None:
            log.warning(
                "Far-side v2 Session Host for %s is kept: a failed start does "
                "not stop it until a verified stop is available", session_id,
            )
            return False
        pids = tuple(
            pid for pid in (spawned.host_pid, spawned.child_pid)
            if isinstance(pid, int) and pid > 1
        )
        return await self._abort_remote_launch(
            spawned.state_file,
            session_id,
            expected_nonce=spawned.nonce,
            pids=pids if len(pids) == 2 else (),
        )

    async def _authority_path(self, session_id: str) -> str:
        get_home = getattr(self._transport, "home_dir", None)
        if callable(get_home):
            home = await get_home()
            return (
                f"{home}/.agent-bridge/session-hosts/"
                f"host-{_safe_session_id(session_id)}.json"
            )
        return (
            f"{self._remote_dir}/hosts/"
            f"host-{_safe_session_id(session_id)}.json"
        )

    async def can_inspect_without_wake(self) -> bool:
        is_running = getattr(self._transport, "is_running", None)
        if callable(is_running):
            return bool(await is_running())
        return True

    async def recover_record(self, session_id: str) -> HostRecord | None:
        """Rebuild a HostRecord from the far-side authority file.

        Used when the frontend DB survived but its local HostIndex did not. The
        record is adopted only after the far side confirms both host and child
        PIDs are alive; transport failure is inconclusive and leaves recovery
        for a later attempt.
        """
        from .endpoints import endpoint_from_ssh_config
        from .host_index import HostRecord

        state_remote = await self._authority_path(session_id)
        state_q = shlex.quote(state_remote)
        rc, out, err = await self._transport.run(
            f"if test -f {state_q}; then cat {state_q}; "
            "else printf __MISSING__; fi",
            timeout=30.0,
        )
        if rc != 0:
            raise ConnectionError(
                f"Remote Session Host authority read failed for {session_id} "
                f"(rc={rc}): {err or out}"
            )
        if (out or "").strip() == "__MISSING__":
            log.info(
                "No remote Session Host authority record for %s",
                session_id,
            )
            return None
        if not out:
            raise ConnectionError(
                f"Remote Session Host authority read was empty for {session_id}"
            )
        try:
            state = json.loads(out)
            recorded_session = str(state["session_id"])
            host_pid = int(state.get("host_pid", state["pid"]))
            child_pid = int(state["child_pid"])
            remote_port = int(state["port"])
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            raise ConnectionError(
                f"Remote Session Host authority record is invalid for {session_id}"
            )
        state_name = str(state.get("state") or "")
        if (
            int(state.get("version", 0)) != 2
            or recorded_session != session_id
            or host_pid <= 1
            or child_pid <= 1
            or remote_port <= 0
        ):
            raise ConnectionError(
                "Remote Session Host authority mismatch for %s (version=%s, "
                "recorded=%s, secured=%s, host_pid=%s, child_pid=%s, port=%s)"
                % (
                    session_id,
                    state.get("version"),
                    recorded_session,
                    bool(state.get("nonce")),
                    host_pid,
                    child_pid,
                    remote_port,
                )
            )
        if state_name not in {"running", "stopped", "child_exited"}:
            raise ConnectionError(
                f"Remote Session Host state is unknown for {session_id}: "
                f"{state_name!r}"
            )
        nonce = str(state.get("nonce") or "")
        if state_name == "running" and not nonce:
            raise ConnectionError(
                f"Running remote Session Host authority is unsecured for "
                f"{session_id}"
            )

        boot_id = str(state.get("boot_id") or "")
        host_start = str(state.get("host_start_ticks") or "")
        child_start = str(state.get("child_start_ticks") or "")
        if not boot_id or not host_start or not child_start:
            raise ConnectionError(
                f"Remote Session Host authority lacks process identity for "
                f"{session_id}"
            )
        alive_cmd = (
            f"b=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || true); "
            f"h=$(awk '{{print $22}}' /proc/{host_pid}/stat 2>/dev/null || true); "
            f"c=$(awk '{{print $22}}' /proc/{child_pid}/stat 2>/dev/null || true); "
            f"test \"$b\" = {shlex.quote(boot_id)} && "
            f"test \"$h\" = {shlex.quote(host_start)} && hv=1 || hv=0; "
            f"test \"$b\" = {shlex.quote(boot_id)} && "
            f"test \"$c\" = {shlex.quote(child_start)} && cv=1 || cv=0; "
            'printf "%s:%s" "$hv" "$cv"'
        )
        async def _probe_liveness() -> tuple[bool, bool, str]:
            alive_rc, alive_out, _alive_err = await self._transport.run(
                alive_cmd,
                timeout=30.0,
            )
            liveness_text = (alive_out or "").strip()
            if (
                alive_rc != 0
                or liveness_text not in {"0:0", "0:1", "1:0", "1:1"}
            ):
                raise ConnectionError(
                    f"Remote Session Host liveness probe was inconclusive for "
                    f"{session_id} (rc={alive_rc}, output={alive_out!r})"
                )
            host_flag, child_flag = liveness_text.split(":", 1)
            return host_flag == "1", child_flag == "1", liveness_text

        host_alive, child_alive, liveness_text = await _probe_liveness()
        should_reap = (
            state_name == "stopped"
            or not host_alive
            or (not child_alive and state_name != "child_exited")
        )
        if should_reap and not nonce and (host_alive or child_alive):
            raise ConnectionError(
                f"Remote Session Host survivor for {session_id} has no launch "
                "nonce; it cannot be stopped through its Host"
            )
        if should_reap:
            # An asymmetric survivor is unsafe (a child without its Host is
            # unreachable; a Host without its child can never serve ACP), and
            # even a dead pair may leave session members behind. The bridge
            # never signals: with the launch nonce the Host is asked to stop
            # its own tree; without one nothing is asked to stop. Either way
            # the far side must confirm the whole launch session is empty.
            try:
                stop = remote_stop_command(
                    state_remote if nonce else "", session_id, nonce,
                    pids=(host_pid, child_pid), boot_id=boot_id,
                )
            except ValueError as exc:
                raise ConnectionError(
                    f"Remote Session Host authority for {session_id} cannot be "
                    "verified through its Host"
                ) from exc
            stop_rc, stop_out, _stop_err = await self._transport.run(stop, timeout=30.0)
            verdict = parse_stop_verdict(stop_rc, stop_out)
            if not verdict.gone:
                raise ConnectionError(
                    f"Remote Session Host cleanup could not verify death for "
                    f"{session_id} ({verdict.reason})"
                )
            log.info(
                "Remote Session Host authority record for %s is not live "
                "(host_pid=%s child_pid=%s liveness=%s state=%s)",
                session_id,
                host_pid,
                child_pid,
                liveness_text,
                state.get("state"),
            )
            raise RemoteHostDeadError(
                f"Remote Session Host is dead for {session_id} "
                f"(host_pid={host_pid}, child_pid={child_pid})"
            )

        reverse = [
            str(spec)
            for spec in (state.get("reverse_forwards") or [])
            if spec
        ]
        config = self._transport.ssh_config()
        extra: dict[str, Any] = {}
        get_extra = getattr(self._transport, "endpoint_extra", None)
        if callable(get_extra):
            extra = get_extra() or {}
        endpoint = endpoint_from_ssh_config(
            config,
            remote_port,
            0,
            kind=self.boundary,
            reverse_forwards=reverse,
            extra=extra,
        )
        return HostRecord(
            session_id=session_id,
            port=0,
            host_pid=host_pid,
            child_pid=child_pid,
            host_version=str(state.get("host_version") or ""),
            protocol_version=int(state.get("protocol_version", 1)),
            state_file=state_remote,
            created_at=float(state.get("created_at") or 0.0),
            nonce=nonce,
            boundary=self.boundary,
            endpoint=endpoint,
            extra={
                "recovered_from_remote": True,
                "remote_authority_v2": True,
                "child_executable": str(state.get("child_executable") or ""),
                "cwd": str(state.get("cwd") or ""),
            },
        )

    def _serving_probe_for_port(
        self,
        relay_port: int,
        *,
        fail_open: bool = True,
    ) -> Callable[[], Awaitable[bool]]:
        from .endpoints import transport_serving_probe
        probe: Callable[[], Awaitable[bool]] = transport_serving_probe(
            self._transport, relay_port, fail_open=fail_open,
            timeout=max(self._ready_timeout, self._relay_ready_timeout),
        )
        return probe

    async def _poll_state(
        self,
        state_remote: str,
        log_remote: str,
        *,
        session_id: str,
        nonce: str,
    ) -> dict[str, Any]:
        """Poll the far-side state file until the Host reports port + child."""
        # Direct-mode SSH (Windows, no ControlMaster) opens a fresh tunnel per
        # poll (~11-20s). Match the 30s floor used by other remote probes while
        # still honoring short ready_timeout values in unit tests.
        min_poll_timeout = 30.0
        max_poll_timeout = 45.0
        deadline = time.time() + self._ready_timeout
        cmd = f"cat {shlex.quote(state_remote)} 2>/dev/null || true"
        poll_floor = min(min_poll_timeout, max(1.0, self._ready_timeout))
        last_rc: int | None = None
        last_err = ""
        while time.time() < deadline:
            remaining = max(0.0, deadline - time.time())
            poll_timeout = min(max_poll_timeout, max(remaining, poll_floor))
            rc, out, err = await self._transport.run(cmd, timeout=poll_timeout)
            last_rc = rc
            last_err = (err or "").strip()
            out = (out or "").strip()
            if out:
                data: dict[str, Any]
                try:
                    data = json.loads(out)
                except json.JSONDecodeError:
                    data = {}
                if (
                    data.get("port")
                    and data.get("child_pid")
                    and data.get("session_id") == session_id
                    and data.get("nonce") == nonce
                ):
                    return data
            await asyncio.sleep(0.5)
        # Surface the Host's own log to explain a launch that never got ready.
        tail = ""
        try:
            _rc, tail, _e = await self._transport.run(
                f"tail -n 40 {shlex.quote(log_remote)} 2>/dev/null || true",
                timeout=poll_floor,
            )
        except Exception:
            pass  # best-effort diagnostics only
        poll_detail = ""
        if last_rc not in (None, 0):
            poll_detail = f"; last poll rc={last_rc}"
            if last_err:
                poll_detail += f" ({last_err[:200]})"
        raise TimeoutError(
            f"remote Session Host did not report ready within "
            f"{self._ready_timeout}s (state={state_remote}{poll_detail}); log tail:\n{tail}"
        )
