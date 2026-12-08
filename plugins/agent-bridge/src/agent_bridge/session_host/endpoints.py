"""Rebuild a local ``-L`` forward from a **persisted** endpoint descriptor.

A remote (CodeSpace / machine-mesh) Session Host is reached over an ``ssh -N -L``
forward. The *live* forward is held by the Spawner while the frontend runs, but a
**restarted** frontend has only the durable :class:`~.host_index.HostIndex`. So
``HostRecord.endpoint`` must carry everything needed to rebuild the forward from
**ssh-manager alone** -- no live Spawner, and (critically) no ``agent-codespaces``
import in the agent-bridge daemon. This module is that codec.

The descriptor is a plain JSON dict (it round-trips through the host index), so it
holds only the serializable :class:`~ssh_manager.SSHConfig` fields plus the
remote/local ports and a ``kind`` tag.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from credential_relay.readiness import build_relay_ping_probe_command
from remote_login_shell import wrap_login_shell
from ssh_manager import (
    LocalForward,
    SSHConfig,
    SupervisedRelayForward,
    build_remote_exec_args,
)
from ssh_manager.process import terminate_ssh_process_tree
from ssh_manager.proxy import create_ssh_subprocess, redaction_kwargs
from ssh_manager.redaction import (
    await_task,
    describe,
    raise_detached,
    redacted_body,
    redacted_call,
)

log = logging.getLogger("agent-bridge.session-host.endpoints")
_PROBE_CLEANUP = "relay probe cleanup"


class CredentialRelayReadinessError(RuntimeError):
    """A required remote credential-relay listener could not be proven ready."""


# OpenSSH reserves 255 for its own connection/transport failures. The relay
# ping command never exits 255, so that status is an unknown result, not an
# authoritative "relay is not serving" answer.
SSH_TRANSPORT_FAILURE_EXIT = 255


class RelayProbeTransportError(RuntimeError):
    """The relay probe could not reach the far side, so serving is unknown."""


def _probe_result(rc: int | None, out: bytes | str | None, *, fail_open: bool) -> bool:
    if rc == SSH_TRANSPORT_FAILURE_EXIT:
        if fail_open:
            return True
        raise RelayProbeTransportError(
            "credential relay probe SSH transport failed (exit 255); serving state unknown"
        )
    if isinstance(out, bytes):
        return rc == 0 and out.strip() == b"OK"
    return rc == 0 and (out or "").strip() == "OK"


def transport_serving_probe(
    transport: Any, relay_port: int, *, fail_open: bool = True, timeout: float = 60.0,
) -> Callable[[], Awaitable[bool]]:
    """Use the selected transport for the existing relay-protocol round trip."""
    async def probe() -> bool:
        try:
            rc, out, _err = await transport.run(
                wrap_login_shell(build_relay_ping_probe_command(relay_port)), timeout=timeout,
            )
        except Exception:
            if fail_open:
                return True
            raise
        return _probe_result(rc, out, fail_open=fail_open)
    return probe


async def wait_for_relay_serving(
    probe: Callable[[], Awaitable[bool]],
    *,
    timeout: float = 60.0,
    interval: float = 0.25,
) -> None:
    """Bound all attempts, including SSH establishment, by one readiness budget."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, timeout)
    last_error: Exception | None = None
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            serving = await asyncio.wait_for(probe(), timeout=remaining)
            if serving:
                return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_error = exc
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(interval, remaining))
    error = CredentialRelayReadinessError(
        "credential relay reverse-forward did not become ready before timeout"
    )
    if last_error is not None:
        raise error from last_error
    raise error


def endpoint_from_ssh_config(
    config: SSHConfig,
    remote_port: int,
    local_port: int,
    *,
    kind: str,
    reverse_forwards: list[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Serialize how to re-forward a remote Host endpoint into a durable dict."""
    return {
        "kind": kind,
        "remote_port": int(remote_port),
        "local_port": int(local_port),
        "reverse_forwards": list(reverse_forwards or []),
        "ssh": {
            "host_alias": config.host_alias,
            "hostname": config.hostname,
            "user": config.user,
            "port": config.port,
            "identity_file": config.identity_file,
            "proxy_command": config.proxy_command,
            "config_file": config.config_file,
            "extra_options": dict(config.extra_options),
        },
        **(extra or {}),
    }


def ssh_config_from_endpoint(endpoint: dict[str, Any]) -> SSHConfig:
    """Rebuild the :class:`SSHConfig` captured in an endpoint descriptor."""
    ssh = endpoint.get("ssh", {})
    return SSHConfig(
        host_alias=ssh.get("host_alias", ""),
        hostname=ssh.get("hostname"),
        user=ssh.get("user"),
        port=ssh.get("port"),
        identity_file=ssh.get("identity_file"),
        proxy_command=ssh.get("proxy_command"),
        config_file=ssh.get("config_file"),
        extra_options=ssh.get("extra_options") or {},
    )


def forward_from_endpoint(endpoint: dict[str, Any]) -> LocalForward:
    """Build a :class:`LocalForward` (not yet established) from a descriptor.

    Pins the previously-advertised ``local_port`` so a cached ``HostRecord.port``
    still resolves after the forward is re-established on reattach. A mesh
    ``ssh`` endpoint's forward keeps its diagnostics value-free and refuses to
    start if the ssh profile would add any forwarding beyond its ``-L``
    (``exact_forwards``).
    """
    config = ssh_config_from_endpoint(endpoint)
    remote_port = int(endpoint["remote_port"])
    local_port = int(endpoint["local_port"])
    if endpoint.get("kind") == "ssh":
        return LocalForward(
            config, remote_port, local_port=local_port, redact_diagnostics=True,
            exact_forwards=True,
        )
    return LocalForward(config, remote_port, local_port=local_port)


def relay_ports_from_reverse_forwards(reverse_forwards: Iterable[str]) -> list[int]:
    """Extract relay listen ports from ``-R`` specs carried in an endpoint.

    The credential relay specs emitted by the CodeSpace transport are
    ``<port>:127.0.0.1:<port>``. Invalid or non-integer specs are ignored so
    older/foreign descriptors degrade to the pre-relay-supervisor behavior.
    """
    ports: list[int] = []
    seen: set[int] = set()
    for spec in reverse_forwards:
        try:
            port = int(str(spec).split(":", 1)[0])
        except (TypeError, ValueError):
            continue
        if port in seen:
            continue
        seen.add(port)
        ports.append(port)
    return ports


def relay_forwards_from_ssh_config(
    config: SSHConfig,
    reverse_forwards: Iterable[str],
    *,
    serving_probe_for_port: Callable[[int], Callable[[], Awaitable[bool]] | None]
    | None = None,
    host_port_resolver: Callable[[], int] | None = None,
    reconnect_gate: Callable[[], Awaitable[bool]] | None = None,
    redact_diagnostics: bool = False,
) -> list[SupervisedRelayForward]:
    """Build dedicated credential-relay supervisors from persisted ``-R`` specs.

    ``host_port_resolver`` (when given) is passed to each supervisor so the
    host-side ``-R`` target follows a relay that rebinds a new port across a
    daemon restart, while the CodeSpace-listen port stays stable (#855).
    ``reconnect_gate`` (when given) stops a supervisor from reconnecting --
    and so re-waking -- a venue that has been stopped. ``redact_diagnostics``
    keeps every supervisor's logs and errors value-free (mesh SSH).
    """
    relays: list[SupervisedRelayForward] = []
    for relay_port in relay_ports_from_reverse_forwards(reverse_forwards):
        serving_probe = (
            serving_probe_for_port(relay_port) if serving_probe_for_port else None
        )
        if redact_diagnostics:
            relay = SupervisedRelayForward(
                config,
                relay_port,
                serving_probe=serving_probe,
                host_port_resolver=host_port_resolver,
                reconnect_gate=reconnect_gate,
                redact_diagnostics=True,
            )
        else:
            relay = SupervisedRelayForward(
                config,
                relay_port,
                serving_probe=serving_probe,
                host_port_resolver=host_port_resolver,
                reconnect_gate=reconnect_gate,
            )
        relays.append(relay)
    return relays


def codespace_reconnect_gate(
    endpoint: dict[str, Any],
) -> Callable[[], Awaitable[bool]] | None:
    """Return a no-wake relay reconnect gate for a CodeSpace ``endpoint``.

    ``None`` for a non-CodeSpace endpoint. The gate reads the CodeSpace state
    from the GitHub API (never over SSH, which would start a stopped one); see
    ``CodeSpaceTransport.reconnect_allowed``.
    """
    name = endpoint.get("codespace")
    if endpoint.get("kind") != "codespace" or not isinstance(name, str) or not name:
        return None
    from .codespace_transport import CodeSpaceTransport

    transport = CodeSpaceTransport(name, str(endpoint.get("repo") or ""))
    return transport.reconnect_allowed


def relay_forwards_from_endpoint(
    endpoint: dict[str, Any],
    *,
    serving_probe_for_port: Callable[[int], Callable[[], Awaitable[bool]] | None]
    | None = None,
    host_port_resolver: Callable[[], int] | None = None,
) -> list[SupervisedRelayForward]:
    """Build credential-relay supervisors from an endpoint descriptor.

    A mesh ``ssh`` endpoint that declares relays is refused, never rebuilt
    (see :func:`.ssh_transport.refuse_mesh_relays`).
    """
    if endpoint.get("kind") == "ssh":
        from .ssh_transport import refuse_mesh_relays

        refuse_mesh_relays(endpoint.get("reverse_forwards"))
    return relay_forwards_from_ssh_config(
        ssh_config_from_endpoint(endpoint),
        list(endpoint.get("reverse_forwards") or []),
        serving_probe_for_port=serving_probe_for_port,
        host_port_resolver=host_port_resolver,
        reconnect_gate=codespace_reconnect_gate(endpoint),
        redact_diagnostics=endpoint.get("kind") == "ssh",
    )


def _refuse_mesh_probe(_relay_port: int) -> Callable[[], Awaitable[bool]]:
    from .ssh_destination import SshEndpointError

    raise_detached(SshEndpointError("the mesh SSH endpoint has no credential relays to probe"))


def endpoint_serving_probe_factory(
    endpoint: dict[str, Any],
    *,
    fail_open: bool = True,
    timeout: float = 60.0,
) -> Callable[[int], Callable[[], Awaitable[bool]]]:
    """Build a ``serving_probe_for_port`` factory for a persisted endpoint.

    Each probe execs a one-shot far-side relay-protocol round-trip check (see
    :func:`build_relay_ping_probe_command`) on the CodeSpace-side relay listen
    port over a **fresh** SSH connection through the shared SSH launcher (no live
    transport is available on the daemon-restart reconstruction path). A ``False``
    result means the ``-R``
    process is alive but the far side is not actually answering as a live
    relay -- e.g. a remote bind that **silently failed** because a stale
    listener from the pre-restart ``-R`` had not been released yet (dotfiles
    #855), or a listener that accepts but never speaks the relay protocol -- so
    the relay supervisor re-establishes until a genuinely live relay answers.
    Transport failures, including an SSH exit 255 returned instead of raised,
    return ``True`` (a health hint, never a reason to churn a possibly-fine
    relay on a transient SSH failure). Set ``fail_open=False``
    for a launch or resume readiness gate where an inconclusive probe must
    block ACP delivery. Failed or cancelled probes reap their owned SSH tree
    before returning; cancellation is never a healthy hint. Mirrors
    ``spawner._serving_probe_for_port`` for the restart path.

    A mesh ``ssh`` endpoint has no relays, so its factory builds no probe:
    asking it for one raises a value-free ``SshEndpointError`` before any ssh
    runs (a probe's fresh connection would not use the route's frozen
    profile). The factory itself is still returned, since a reattach asks for
    one even when there is nothing to probe.
    """
    if endpoint.get("kind") == "ssh":
        return _refuse_mesh_probe
    config = ssh_config_from_endpoint(endpoint)
    # Mesh probes are refused above; the redaction policy stays wired for
    # when mesh relays return.
    redact = False

    def _for_port(relay_port: int) -> Callable[[], Awaitable[bool]]:
        probe = build_relay_ping_probe_command(relay_port)
        argv = build_remote_exec_args(
            config, wrap_login_shell(probe), connect_timeout=timeout,
        )

        async def _round_trip() -> bool:
            proc = None
            try:
                proc = await create_ssh_subprocess(
                    *argv,
                    config=config,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    **redaction_kwargs(redact),
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except BaseException as exc:
                if proc is not None:
                    # Under the policy the cleanup task's body leaves value-free,
                    # so what it stores (and asyncio may report at shutdown) is
                    # too, and its failure is read without raising that object.
                    cleanup = asyncio.ensure_future(redacted_body(
                        redact, _PROBE_CLEANUP,
                        functools.partial(terminate_ssh_process_tree, proc),
                        passthrough=(Exception,),
                    ))
                    try:
                        await await_task(
                            redact, _PROBE_CLEANUP, cleanup, log, passthrough=(Exception,),
                        )
                    except Exception as cleanup_exc:
                        if redact:
                            log.warning("SSH probe cleanup failed (%s)", describe(cleanup_exc))
                        else:
                            log.warning("SSH probe cleanup failed", exc_info=True)
                if fail_open and isinstance(exc, Exception):
                    return True
                raise
            return _probe_result(proc.returncode, out or b"", fail_open=fail_open)

        async def _probe() -> bool:
            return await redacted_call(redact, "relay probe", _round_trip())

        return _probe

    return _for_port
