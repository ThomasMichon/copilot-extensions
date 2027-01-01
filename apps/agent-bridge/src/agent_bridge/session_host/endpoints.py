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
import dataclasses
import functools
import logging
import time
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
from ssh_manager.redaction import await_task, describe, redacted_body, redacted_call

log = logging.getLogger("agent-bridge.session-host.endpoints")
_PROBE_CLEANUP = "relay probe cleanup"


class CredentialRelayReadinessError(RuntimeError):
    """A required remote credential-relay listener could not be proven ready."""


class CodespaceAccountCredentialError(RuntimeError):
    """An explicitly bound CodeSpace GitHub account could not mint a token."""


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


def _explicit_codespace_account(endpoint: dict[str, Any]) -> str | None:
    raw = endpoint.get("gh_account")
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


def with_cached_codespace_process_env(
    config: SSHConfig, endpoint: dict[str, Any],
) -> SSHConfig:
    """Attach any already-cached CodeSpace-bound ``gh`` env to *config* without I/O.

    Fails closed with :class:`CodespaceAccountCredentialError` when *endpoint*
    explicitly binds a ``gh_account`` whose token has not been resolved, so an
    SSH launch can never silently inherit an unrelated ambient ``gh`` account.
    """
    if config.process_env is not None or endpoint.get("kind") != "codespace":
        return config
    name = endpoint.get("codespace")
    if not isinstance(name, str) or not name.strip():
        return config
    from .codespace_transport import cached_codespace_gh_env

    account = _explicit_codespace_account(endpoint)
    gh_env = cached_codespace_gh_env(name, account=account)
    if gh_env is None:
        if account is not None:
            raise CodespaceAccountCredentialError(
                f"Bound CodeSpace GitHub account '{account}' token is unavailable for {name}"
            )
        return config
    return dataclasses.replace(config, process_env=gh_env)


async def prewarm_codespace_endpoint_env(
    endpoint: dict[str, Any], *, force_refresh: bool = False,
    require_verified_access: bool = False,
) -> dict[str, str] | None:
    """Resolve and cache the CodeSpace-bound ``gh`` env off the event loop.

    Raises :class:`CodespaceAccountCredentialError` when *endpoint* names an
    explicit ``gh_account`` whose token cannot be minted.
    """
    if endpoint.get("kind") != "codespace":
        return None
    name = endpoint.get("codespace")
    account = _explicit_codespace_account(endpoint)
    if require_verified_access:
        if "codespace" not in endpoint and account is None:
            return None
        if not isinstance(name, str) or not name or name.strip() != name:
            raise CodespaceAccountCredentialError("Invalid recorded CodeSpace name")
    if not isinstance(name, str) or not name.strip():
        return None
    from .codespace_transport import resolve_codespace_gh_env

    try:
        _acct, gh_env = await asyncio.to_thread(
            resolve_codespace_gh_env, name, account=account, force_refresh=force_refresh,
            require_verified_access=require_verified_access,
        )
    except Exception as exc:
        if account is not None:
            raise CodespaceAccountCredentialError(
                f"Could not mint GitHub token for bound CodeSpace account '{account}'"
            ) from exc
        if require_verified_access:
            raise CodespaceAccountCredentialError(
                "Could not verify access to the recorded CodeSpace"
            ) from exc
        log.debug("CodeSpace gh env resolution failed for %s", name, exc_info=True)
        return None
    if gh_env is None and account is not None:
        raise CodespaceAccountCredentialError(
            f"Could not mint GitHub token for bound CodeSpace account '{account}'"
        )
    return gh_env


async def _refresh_container_endpoint_config(
    config: SSHConfig, endpoint: dict[str, Any],
) -> SSHConfig:
    if endpoint.get("kind") != "container":
        return config
    name = endpoint.get("container")
    if not isinstance(name, str) or not name.strip():
        return config
    from .container_ssh_refresh import refresh_container_ssh_config

    raw_state = endpoint.get("state_command")
    state_cmd = [str(item) for item in raw_state] if isinstance(raw_state, list) else None
    raw_provider = endpoint.get("provider_command")
    provider_cmd = [str(item) for item in raw_provider] if isinstance(raw_provider, list) else None
    expected = endpoint.get("expected_instance")
    expected_instance = str(expected).strip() if isinstance(expected, str) and expected.strip() else None
    return await refresh_container_ssh_config(
        name.strip(),
        config,
        state_command=state_cmd,
        provider_command=provider_cmd,
        expected_instance=expected_instance,
    )


async def prepare_endpoint_for_connect(endpoint: dict[str, Any]) -> dict[str, Any]:
    """Prewarm CodeSpace credentials or refresh a container SSH broker endpoint."""
    kind = endpoint.get("kind")
    if kind == "codespace":
        await prewarm_codespace_endpoint_env(endpoint)
        return endpoint
    if kind == "container":
        base = ssh_config_from_endpoint(endpoint)
        refreshed = await _refresh_container_endpoint_config(base, endpoint)
        if refreshed != base:
            from .container_ssh_refresh import ssh_config_to_dict

            return {**endpoint, "ssh": ssh_config_to_dict(refreshed)}
    return endpoint


async def refresh_forward_endpoint_env(forward: Any, endpoint: dict[str, Any]) -> dict[str, Any]:
    """Refresh an existing forward's CodeSpace env or container SSH broker before relaunch."""
    kind = endpoint.get("kind")
    if kind == "container":
        cfg = getattr(forward, "_config", None)
        base = cfg if isinstance(cfg, SSHConfig) else ssh_config_from_endpoint(endpoint)
        refreshed = await _refresh_container_endpoint_config(base, endpoint)
        if isinstance(cfg, SSHConfig):
            forward._config = refreshed
        if refreshed != ssh_config_from_endpoint(endpoint):
            from .container_ssh_refresh import ssh_config_to_dict

            return {**endpoint, "ssh": ssh_config_to_dict(refreshed)}
        return endpoint
    if kind != "codespace":
        return endpoint
    gh_env = await prewarm_codespace_endpoint_env(endpoint, force_refresh=True)
    if gh_env is None:
        return endpoint
    cfg = getattr(forward, "_config", None)
    if not isinstance(cfg, SSHConfig):
        return endpoint
    if isinstance(cfg.process_env, dict):
        cfg.process_env.clear()
        cfg.process_env.update(gh_env)
    else:
        forward._config = dataclasses.replace(cfg, process_env=dict(gh_env))
    return endpoint


async def enrich_endpoint_ssh_config(
    config: SSHConfig, endpoint: dict[str, Any],
    *, require_verified_access: bool = False,
) -> SSHConfig:
    """Return *config* with CodeSpace env or container SSH broker coordinates refreshed."""
    if endpoint.get("kind") == "container":
        return await _refresh_container_endpoint_config(config, endpoint)
    if config.process_env is not None or endpoint.get("kind") != "codespace":
        return config
    gh_env = await prewarm_codespace_endpoint_env(
        endpoint, require_verified_access=require_verified_access,
    )
    if gh_env is None:
        return config
    return dataclasses.replace(config, process_env=gh_env)


def forward_from_endpoint(endpoint: dict[str, Any]) -> LocalForward:
    """Build a :class:`LocalForward` (not yet established) from a descriptor.

    Pins the previously-advertised ``local_port`` so a cached ``HostRecord.port``
    still resolves after the forward is re-established on reattach. A mesh
    ``ssh`` endpoint's forward keeps its diagnostics value-free.
    """
    config = with_cached_codespace_process_env(ssh_config_from_endpoint(endpoint), endpoint)
    remote_port = int(endpoint["remote_port"])
    local_port = int(endpoint["local_port"])
    if endpoint.get("kind") == "ssh":
        return LocalForward(
            config, remote_port, local_port=local_port, redact_diagnostics=True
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
    config_provider: Callable[[], SSHConfig] | None = None,
    redact_diagnostics: bool = False,
) -> list[SupervisedRelayForward]:
    """Build dedicated credential-relay supervisors from persisted ``-R`` specs.

    ``host_port_resolver`` (when given) is passed to each supervisor so the
    host-side ``-R`` target follows a relay that rebinds a new port across a
    daemon restart, while the CodeSpace-listen port stays stable (#855).
    ``reconnect_gate`` (when given) stops a supervisor from reconnecting --
    and so re-waking -- a venue that has been stopped. ``config_provider``
    (when given alongside ``reconnect_gate``) refreshes each supervisor's
    captured :class:`SSHConfig` after an allowed gate check.
    ``redact_diagnostics`` keeps every supervisor's logs and errors value-free
    (mesh SSH).
    """
    relays: list[SupervisedRelayForward] = []
    effective_gate = reconnect_gate
    if reconnect_gate is not None and config_provider is not None:
        orig_gate = reconnect_gate

        async def _syncing_gate() -> bool:
            allowed = await orig_gate()
            if allowed:
                latest = config_provider()
                for item in relays:
                    item._config = latest
            return allowed

        effective_gate = _syncing_gate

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
                reconnect_gate=effective_gate,
                redact_diagnostics=True,
            )
        else:
            relay = SupervisedRelayForward(
                config,
                relay_port,
                serving_probe=serving_probe,
                host_port_resolver=host_port_resolver,
                reconnect_gate=effective_gate,
            )
        relays.append(relay)
    return relays


def codespace_reconnect_gate(
    endpoint: dict[str, Any],
    *,
    shared_env: dict[str, str] | None = None,
) -> Callable[[], Awaitable[bool]] | None:
    """Return a no-wake relay reconnect gate for a CodeSpace ``endpoint``.

    ``None`` for a non-CodeSpace endpoint. The gate reads the CodeSpace state
    from the GitHub API (never over SSH, which would start a stopped one); see
    ``CodeSpaceTransport.reconnect_allowed``. When *shared_env* is provided, a
    successful check refreshes that dict in place with the resolved owning
    account's ``GH_TOKEN`` environment so subsequent reconnects stay pinned.
    """
    name = endpoint.get("codespace")
    if endpoint.get("kind") != "codespace" or not isinstance(name, str) or not name:
        return None
    from .codespace_transport import CodeSpaceTransport

    raw_account = endpoint.get("gh_account")
    account = raw_account if isinstance(raw_account, str) and raw_account.strip() else None
    transport = CodeSpaceTransport(name, str(endpoint.get("repo") or ""), gh_account=account)
    if shared_env is None:
        return transport.reconnect_allowed

    async def _gate() -> bool:
        allowed = await transport.reconnect_allowed()
        if allowed:
            fresh = getattr(transport._source, "gh_env", None)
            if isinstance(fresh, dict) and fresh:
                shared_env.clear()
                shared_env.update(fresh)
        return allowed

    return _gate


def container_reconnect_gate(
    endpoint: dict[str, Any],
    *,
    config_box: list[SSHConfig],
) -> Callable[[], Awaitable[bool]] | None:
    """Return a non-waking relay reconnect gate for a container ``endpoint``.

    Verifies the pinned container is still running (returning ``False`` to
    retire the supervisor on confirmed stop/replacement, or raising on an
    inconclusive state query), then refreshes the Windows SSH broker endpoint
    and updates ``config_box[0]`` before allowing the reconnect dial.
    """
    name = endpoint.get("container")
    raw_state = endpoint.get("state_command")
    if (
        endpoint.get("kind") != "container"
        or not isinstance(name, str)
        or not name.strip()
        or not isinstance(raw_state, list)
        or not raw_state
    ):
        return None
    from .container_ssh_refresh import host_alias_id_prefix, query_container_running

    state_cmd = [str(item) for item in raw_state]
    expected = endpoint.get("expected_instance")
    expected_prefix = (
        expected[:12].lower()
        if isinstance(expected, str) and len(expected) >= 12
        else host_alias_id_prefix(config_box[0].host_alias)
    )

    async def _gate() -> bool:
        running = await query_container_running(
            name.strip(),
            state_command=state_cmd,
            expected_prefix=expected_prefix,
        )
        if not running:
            return False
        config_box[0] = await _refresh_container_endpoint_config(
            config_box[0], endpoint,
        )
        return True

    return _gate


def relay_forwards_from_endpoint(
    endpoint: dict[str, Any],
    *,
    serving_probe_for_port: Callable[[int], Callable[[], Awaitable[bool]] | None]
    | None = None,
    host_port_resolver: Callable[[], int] | None = None,
) -> list[SupervisedRelayForward]:
    """Build credential-relay supervisors from an endpoint descriptor."""
    config = with_cached_codespace_process_env(ssh_config_from_endpoint(endpoint), endpoint)
    shared_env = config.process_env if isinstance(config.process_env, dict) else None
    config_box = [config]
    gate = (
        container_reconnect_gate(endpoint, config_box=config_box)
        if endpoint.get("kind") == "container"
        else codespace_reconnect_gate(endpoint, shared_env=shared_env)
    )
    return relay_forwards_from_ssh_config(
        config,
        list(endpoint.get("reverse_forwards") or []),
        serving_probe_for_port=serving_probe_for_port,
        host_port_resolver=host_port_resolver,
        reconnect_gate=gate,
        config_provider=(lambda: config_box[0]) if endpoint.get("kind") == "container" else None,
        redact_diagnostics=endpoint.get("kind") == "ssh",
    )


_CONTAINER_PROBE_FRESH_TTL = 60.0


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

    A mesh ``ssh`` endpoint's probes, like its forward and relays, launch ssh
    under ssh-manager's redaction policy (no raw proxy stderr or traceback in
    logs), log a cleanup failure by its type only, and raise a
    ``fail_open=False`` failure as a value-free
    :class:`~ssh_manager.redaction.RedactedSSHConnectionError` with no chain.
    """
    # Capture the unpinned base config so every probe round-trip resolves
    # through the TTL-aware helper and picks up rotated tokens dynamically.
    base_config = ssh_config_from_endpoint(endpoint)
    redact = endpoint.get("kind") == "ssh"
    container_cache: list[tuple[float, SSHConfig]] = []

    def _for_port(relay_port: int) -> Callable[[], Awaitable[bool]]:
        probe = build_relay_ping_probe_command(relay_port)
        is_container = endpoint.get("kind") == "container"

        async def _exec_probe(probe_config: SSHConfig) -> tuple[int | None, bytes]:
            proc = None
            try:
                argv = build_remote_exec_args(
                    probe_config, wrap_login_shell(probe), connect_timeout=timeout,
                )
                proc = await create_ssh_subprocess(
                    *argv,
                    config=probe_config,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    **redaction_kwargs(redact),
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                return proc.returncode, out or b""
            except BaseException:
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
                raise

        async def _round_trip() -> bool:
            used_warm_cache = False
            try:
                if is_container:
                    now = time.monotonic()
                    if container_cache and (now - container_cache[0][0]) < _CONTAINER_PROBE_FRESH_TTL:
                        probe_config = container_cache[0][1]
                        used_warm_cache = True
                    else:
                        probe_config = await enrich_endpoint_ssh_config(
                            container_cache[0][1] if container_cache else base_config,
                            endpoint,
                        )
                        container_cache[:] = [(time.monotonic(), probe_config)]
                else:
                    probe_config = await enrich_endpoint_ssh_config(base_config, endpoint)
                rc, out = await _exec_probe(probe_config)
                if is_container:
                    if rc == SSH_TRANSPORT_FAILURE_EXIT:
                        container_cache.clear()
                        if used_warm_cache:
                            used_warm_cache = False
                            probe_config = await enrich_endpoint_ssh_config(base_config, endpoint)
                            container_cache[:] = [(time.monotonic(), probe_config)]
                            rc, out = await _exec_probe(probe_config)
                            if rc == SSH_TRANSPORT_FAILURE_EXIT:
                                container_cache.clear()
                            else:
                                container_cache[:] = [(time.monotonic(), probe_config)]
                    else:
                        # Successful SSH traffic keeps the Windows broker alive.
                        container_cache[:] = [(time.monotonic(), probe_config)]
            except Exception:
                if is_container:
                    container_cache.clear()
                    if used_warm_cache:
                        try:
                            probe_config = await enrich_endpoint_ssh_config(base_config, endpoint)
                            container_cache[:] = [(time.monotonic(), probe_config)]
                            rc, out = await _exec_probe(probe_config)
                            if rc == SSH_TRANSPORT_FAILURE_EXIT:
                                container_cache.clear()
                            else:
                                container_cache[:] = [(time.monotonic(), probe_config)]
                            return _probe_result(rc, out, fail_open=fail_open)
                        except Exception:
                            container_cache.clear()
                            if fail_open:
                                return True
                            raise
                if fail_open:
                    return True
                raise
            return _probe_result(rc, out, fail_open=fail_open)

        async def _probe() -> bool:
            return await redacted_call(redact, "relay probe", _round_trip())

        return _probe

    return _for_port
