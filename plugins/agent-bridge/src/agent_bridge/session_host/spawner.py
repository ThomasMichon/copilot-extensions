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
import re
import secrets
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from agent_procutil import no_window_flags
from remote_login_shell import wrap_login_shell

from .launch_stage import LAUNCH_STAGES as LAUNCH_STAGES
from .launch_stage import CommandNotSentError as CommandNotSentError
from .launch_stage import STAGE_TEXT as _STAGE_TEXT
from .launch_stage import STATE_EXISTS_EXIT as STATE_EXISTS_EXIT
from .launch_stage import RemoteLaunchStageError as RemoteLaunchStageError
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
    the Host/child lifetime.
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
        """Best-effort teardown of owned forwards."""
        for relay in _as_list(self.relay):
            with contextlib.suppress(Exception):
                await relay.stop()
        if self.forward is not None:
            with contextlib.suppress(Exception):
                await self.forward.cancel()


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
        self, command: str, *, timeout: float = 60.0, raw_stdout: bool = False,
    ) -> tuple[int, str, str]:
        """Run a shell command on the far side; return ``(rc, stdout, stderr)``.

        ``raw_stdout`` keeps stdout's trailing whitespace (a stop verdict must
        be the reply's exact final line)."""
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
    replace_state: bool = True,
    login_shell: str = "bash",
) -> str:
    """Assemble the far-side login-shell command that launches a survivable Host.

    ``setsid nohup … </dev/null &`` detaches the Host from the launch SSH channel
    so it **outlives the channel closing** (the POSIX survival seam, validated in
    the #145 live proof), while ``PR_SET_PDEATHSIG`` inside the Host still ties
    the copilot child's life to the Host. The nonce rides in via the env (off the
    command line). By default an earlier state file is removed first; with
    ``replace_state=False`` the command instead exits
    :data:`STATE_EXISTS_EXIT`, starting nothing, while any file (or symlink)
    exists at ``state_remote``, so a launch never deletes another launch's
    authority. Fresh hosts use ACP lifetime: disconnect is not a stop
    request, and unqualified idle evidence cannot expire the child. The reap
    options remain accepted by the core but apply only to legacy lifetime.
    Paths are POSIX (the far side is Linux); the command is POSIX shell, run
    as ``login_shell -lc`` (a POSIX login shell the caller validated).
    """
    import posixpath

    state_dir = posixpath.dirname(state_remote)
    dirs = sorted({d for d in map(posixpath.dirname, (state_remote, log_remote)) if d})
    prep = f"mkdir -p {' '.join(map(shlex.quote, dirs))} || exit 1; " if dirs else ""
    if state_dir:
        state = shlex.quote(state_remote)
        prep += f"chmod 700 {shlex.quote(state_dir)} || exit 1; "
        prep += (
            f"rm -f {state} || exit 1; " if replace_state
            else f"if [ -e {state} ] || [ -L {state} ]; then exit {STATE_EXISTS_EXIT}; fi; "
        )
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
    return wrap_login_shell(prep + launch, login_shell)


class CodeSpaceSpawner:
    """Bootstrap a survivable Session Host on the far side of a remote boundary.

    Ships the content-hashed host bundle (cache-hit skips re-shipping), launches
    it detached on the far side, reads back the remote port from the Host's state
    file, and stands up an ``ssh -N -L`` forward so the frontend dials
    ``127.0.0.1:<local_port>`` exactly as for a local Host. ``refresh_endpoint``
    re-establishes the forward after a transport drop; ``endpoint`` captures how
    to rebuild it from the host index alone after a frontend restart.

    Boundary-agnostic given a :class:`RemoteTransport`; named for its first
    consumer (CodeSpaces). The mesh SSH spawner
    (:class:`~.ssh_spawner.MeshSshSpawner`) subclasses it through the
    diagnostic and bundle seams below.
    """

    #: Opt-in for boundaries whose ssh diagnostics must stay out of logs and
    #: errors (forwards and relays then log and raise value-free) and whose
    #: ``-L`` must be the only forward its ssh process opens (``exact_forwards``).
    redact_ssh_diagnostics: bool = False
    #: Whether a launch removes an earlier state file at its path (see
    #: :func:`build_remote_launch`); a boundary whose Hosts outlive the bridge
    #: refuses instead.
    replace_launch_state: bool = True
    #: The far-side login shell the launch runs under (see :func:`build_remote_launch`).
    launch_shell: str = "bash"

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

    @property
    def transport(self) -> RemoteTransport:
        """Remote execution seam used by shared pre-launch policy."""
        return self._transport

    async def _ensure_bundle(self, local_path: str, remote_path: str) -> None:
        """Make sure the far side holds the content-hashed host bundle."""
        # Cache by content hash: only ship when the far side lacks this bundle.
        if not await self._transport.path_exists(remote_path):
            await self._transport.push_file(local_path, remote_path)

    def _preflight_command(self, remote_bundle: str) -> str:
        """The bundle's support check; a subclass may run it as its launch runs."""
        return f"python3 -I -S {shlex.quote(remote_bundle)} --support-json"

    def _remote_failure_detail(self, rc: int, out: str, err: str) -> str:
        """Describe a failed far-side command in an error message."""
        return f"(rc={rc}): {err or out}"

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
        except BaseException:
            for relay in preparation_relays:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await relay.stop()
            raise

    async def _spawn(
        self, child_argv: list[str], *, cwd: str | None, env: dict[str, str] | None,
        session_id: str, preparation_relays: list[Any],
    ) -> SpawnedHost:
        from ssh_manager import LocalForward, prepare_exact_forward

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
        await self._ensure_bundle(str(bundle_path), remote_bundle)

        # Select support from the actual receiving artifact before provisioning
        # or launching a child, not from the controller's package version.
        preflight = self._preflight_command(remote_bundle)
        preflight_rc, preflight_out, preflight_err = await self._transport.run(
            preflight, timeout=30.0,
        )
        if preflight_rc != 0:
            raise RemoteLaunchStageError(
                _STAGE_TEXT["preflight"] + " "
                + self._remote_failure_detail(preflight_rc, preflight_out, preflight_err),
                stage="preflight", returncode=preflight_rc,
                stderr_present=bool(preflight_err),
            )
        try:
            support = json.loads(preflight_out)
        except (ValueError, TypeError, RecursionError):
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
            raise RemoteLaunchStageError(_STAGE_TEXT["support"], stage="support")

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

        config = self._transport.ssh_config()
        # The exact tunnel's profile is frozen and vetted before anything is admitted.
        tunnel = await prepare_exact_forward(config, redact_diagnostics=True) if (
            self.redact_ssh_diagnostics) else config
        from ..relay_state import get_live_relay_port
        relays = relay_forwards_from_ssh_config(
            config, reverse, serving_probe_for_port=self._serving_probe_for_port,
            host_port_resolver=lambda: get_live_relay_port() or 0,
            reconnect_gate=getattr(self._transport, "reconnect_allowed", None),
            redact_diagnostics=self.redact_ssh_diagnostics,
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

        launch = build_remote_launch(
            remote_bundle, state_remote, log_remote, child_argv,
            nonce=nonce, cwd=cwd, session_id=session_id,
            host_version=__version__, reverse_forwards=reverse,
            unexpected_reap_seconds=self._unexpected_reap_seconds,
            active_reap_seconds=self._active_reap_seconds,
            policy_context=policy_context,
            replace_state=self.replace_launch_state, login_shell=self.launch_shell,
        )
        durable = await self._admit_launch(session_id, nonce)
        try:
            rc, out, err = await self._transport.run(launch, timeout=self._launch_timeout)
        except BaseException as exc:
            # Only a transport's proof that nothing was sent skips the stop (and
            # only without durable admission); any other failure or a cancel may
            # have started the Host after submission, so it keeps the claim.
            if durable or not isinstance(exc, CommandNotSentError):
                await self._require_remote_cleanup(state_remote, session_id, nonce, exc)
            raise
        if rc == STATE_EXISTS_EXIT and not self.replace_launch_state:
            # Another launch's authority file is in place and nothing was
            # started; that launch, not this one, owns any cleanup.
            raise RemoteSpawnCleanupPendingError(
                f"an earlier remote Session Host launch for {session_id} still "
                "has an authority file; nothing was launched"
            )
        try:
            if rc != 0:
                raise RemoteLaunchStageError(
                    _STAGE_TEXT["launch"] + " " + self._remote_failure_detail(rc, out, err),
                    stage="launch", returncode=rc, stderr_present=bool(err),
                )
            state = await self._poll_state(
                state_remote,
                log_remote,
                session_id=session_id,
                nonce=nonce,
            )
        except BaseException as exc:
            await self._require_remote_cleanup(state_remote, session_id, nonce, exc)
            raise
        remote_port = int(state["port"])
        host_pid = int(state["pid"])
        child_pid = int(state["child_pid"])
        protocol_version = int(state.get("protocol_version", proto.PROTOCOL_VERSION))

        # Transport reverse-forwards (the credential relay) get dedicated supervisors so a
        # detached Host keeps a relay; a CodeSpace one never reconnects to a stopped box.
        exact = self.redact_ssh_diagnostics
        forward = LocalForward(tunnel, remote_port, redact_diagnostics=exact, exact_forwards=exact)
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
                    "Credential relay supervisor failed to start for session %s "
                    "(boundary=%s, stage=start, %s); continuing auth-light",
                    session_id, self.boundary, type(exc).__name__,
                    exc_info=not self.redact_ssh_diagnostics,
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
            _refresh=_refresh,
        )

    async def _admit_launch(self, session_id: str, nonce: str) -> bool:
        """Called once, just before the detached launch command is sent.

        A subclass whose far side outlives the bridge records the submission
        durably here (or raises to refuse it) and returns True: only such a
        launch is stopped when sending it fails. Nothing has been launched yet.
        """
        return False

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
            rc, out, _err = await self._transport.run(command, timeout=30.0, raw_stdout=True)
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
        """Stop one launched remote Host and retire its authority record."""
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
            stop_rc, stop_out, _stop_err = await self._transport.run(
                stop, timeout=30.0, raw_stdout=True,
            )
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
        deadline = time.time() + self._ready_timeout
        cmd = f"cat {shlex.quote(state_remote)} 2>/dev/null || true"
        while time.time() < deadline:
            _rc, out, _err = await self._transport.run(cmd, timeout=15.0)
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
                timeout=15.0,
            )
        except Exception:
            pass  # best-effort diagnostics only
        raise TimeoutError(
            f"remote Session Host did not report ready within "
            f"{self._ready_timeout}s (state={state_remote}); log tail:\n{tail}"
        )
