"""Launch a far-side Session Host v2 from the bridge (design section 6.1).

The bridge journals a v2 launch before it runs (I5) and moves it to
``live`` only on positive proof: the authenticated handshake over the new
forward. Nothing here removes a journalled launch. A launch whose outcome
is not proven keeps its ``launching`` record, and the caller retains the
session (:class:`FarSideLaunchPendingError`); settling such a record is the
job of rediscovery and fencing, not of this module.

This module spawns no process itself. The far-side commands run through
the transport's ``run``, which holds its ssh or exec process until that
process's wait settles, and the forward is a ``LocalForward`` that holds
its ssh process until ``cancel`` settles it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from remote_login_shell import wrap_login_shell

from ..committed_cleanup import settle_held
from . import far_side_client, far_side_v2, host_record_v2
from .host_record import HostIndexFenceError, HostRecord
from .index_writer import IndexJob, run_index_job
from .spawner import RemoteSpawnCleanupPendingError, SpawnedHost

log = logging.getLogger("agent-bridge.session-host.far-side-launch")

PROTOCOL_ENV = "AGENT_BRIDGE_FAR_SIDE_PROTOCOL"
"""Test-only override of the far-side protocol setting: ``1`` or ``2``."""

V2_BOUNDARIES = frozenset({"container", "codespace"})
"""Boundaries that may launch v2; a mesh ssh target joins after fencing lands."""

LAUNCH_TIMEOUT_S = 90.0
"""Bound on the ``--launch-v2`` exec: the far side waits 5 s for the secret
and 60 s for the Host's ready report."""

PREPARE_TIMEOUT_S = 30.0


class FarSideLaunchPendingError(RemoteSpawnCleanupPendingError):
    """A v2 launch whose outcome is not proven; its record is kept.

    ``code`` is value free. The caller retains the session, as for any
    remote cleanup that is pending.
    """

    def __init__(self, code: str, session_id: str) -> None:
        super().__init__(
            f"far-side Session Host launch for {session_id} is unsettled ({code}); "
            "retaining its launch record"
        )
        self.code = code


class FarSideLaunchRefused(RuntimeError):
    """The far side refused before anything was journalled; nothing to settle.

    ``code`` is value free: ``prepare-<reason>``, ``foreign-launch`` (the
    session dir holds a claim, hint or unreadable entry the bridge cannot
    settle yet), ``incomplete`` (the far side could not list the dir),
    ``launch-<reason>`` (the launch arguments are invalid), ``route`` (no
    endpoint descriptor could be built), ``reserve-lock`` or
    ``reserve-invalid``.
    """

    def __init__(self, code: str, session_id: str) -> None:
        super().__init__(f"far-side Session Host launch for {session_id} refused ({code})")
        self.code = code


def resolve_far_side_protocol(
    setting: object, environ: Mapping[str, str], support: object, boundary: object,
) -> int:
    """The protocol a launch uses: 2 only when asked for and offered, else 1.

    ``setting`` is the configured protocol; the test-only environment value
    ``1`` or ``2`` overrides it, and anything else there is ignored. A v2
    request still launches v1 unless the boundary may launch v2 and the
    receiving bundle's ``--support-json`` reply offers v2 auth and
    registration.
    """
    requested = type(setting) is int and setting == 2
    override = environ.get(PROTOCOL_ENV)
    if type(override) is str and override.strip() in ("1", "2"):
        requested = override.strip() == "2"
    return 2 if (
        requested and type(boundary) is str and boundary in V2_BOUNDARIES
        and far_side_v2.supports_v2(support)
    ) else 1


@dataclass
class LaunchedV2:
    """A proven v2 launch: its ``live`` record and the forward that reaches it."""

    record: HostRecord
    forward: Any
    local_port: int
    snapshot: dict[str, Any]


def _private_pid_mode(boundary: str, identity: Mapping[str, Any]) -> bool:
    """Whether PID 1 restarts with the venue: a container in its own PID namespace."""
    mode = identity.get("pid_mode")
    return boundary == "container" and identity.get("kind") == "container" and (
        type(mode) is str and mode == ""
    )


async def _journal(index: Any, op: str, *args: Any, **kwargs: Any) -> HostRecord:
    record: HostRecord = await run_index_job(
        IndexJob(index, op, args, kwargs), f"far-side launch {op}",
    )
    return record


async def _release(
    stops: Iterable[Callable[[], Awaitable[object]]], error: BaseException,
) -> BaseException:
    """Settle every holder a failed launch still has; the exception to raise then.

    Each holder's stop runs to its end (:func:`.committed_cleanup.settle_held`),
    so a cancellation never abandons one part-way and never skips a later
    one. ``error`` keeps its classification, except that a cancellation
    landing while an ordinary failure's holders settle is the one raised:
    once, after they all settle, chained to the failure. A cancelled
    launch's own ``CancelledError`` is raised once, never a second one.
    """
    if await settle_held(stops, "far-side launch cleanup") and isinstance(error, Exception):
        cancelled = asyncio.CancelledError()
        cancelled.__cause__ = error
        return cancelled
    return error


async def launch_v2(
    transport: Any,
    journal: Any,
    *,
    bundle: str,
    session_id: str,
    child_argv: Sequence[str],
    boundary: str,
    config: Any,
    endpoint_for: Callable[[int, int], dict[str, Any]],
    runtime_identity: Callable[[], Awaitable[dict[str, Any]]],
    cwd: str | None = None,
    policy_context: str | None = None,
    host_version: str = "",
    launch_timeout: float = LAUNCH_TIMEOUT_S,
    inspect_timeout: float = far_side_client.INSPECT_TIMEOUT_S,
    forward_factory: Callable[[Any, int], Any] | None = None,
) -> LaunchedV2:
    """Prepare, journal, launch and prove one v2 Host (section 6.1, steps 3-7).

    ``journal`` is the bridge's Host index; its transactions run on the
    index writer. ``endpoint_for(remote_port, local_port)`` is the durable
    descriptor a restarted bridge re-forwards from. The ``launching``
    record already carries it, with both ports 0 (unknown until live), so
    a bridge that loses the launch after its exec can still find the Host.
    Raises :class:`FarSideLaunchRefused` when nothing was journalled, and
    :class:`FarSideLaunchPendingError` once the launch is journalled but
    not proven live. A cancellation is re-raised after the forward, if any,
    is settled; it too leaves the record.
    """
    try:
        route = endpoint_for(0, 0)
    except Exception:  # noqa: BLE001 -- refused before any remote effect
        raise FarSideLaunchRefused("route", session_id) from None
    before = await runtime_identity()
    try:
        rc, out, _err = await transport.run(
            far_side_v2.prepare_command(bundle, session_id), timeout=PREPARE_TIMEOUT_S,
        )
        prepared = far_side_v2.parse_prepare(rc, out, session_id=session_id)
    except far_side_v2.FarSideRefusal as refusal:
        raise FarSideLaunchRefused(f"prepare-{refusal.code}", session_id) from None
    except far_side_v2.FarSideError as error:
        raise FarSideLaunchRefused(f"prepare-{error.code}", session_id) from None
    after = await runtime_identity()
    if not prepared.complete:
        raise FarSideLaunchRefused("incomplete", session_id)
    if prepared.claims or prepared.hints or prepared.unreadable:
        # Fencing a foreign launch (section 10.5) needs its own durable token.
        raise FarSideLaunchRefused("foreign-launch", session_id)

    pinned = dict(before) if before and before == after else {}
    launch_id = far_side_v2.new_launch_id()
    secret = far_side_v2.new_launch_secret()
    try:
        # Built before the intent so bad arguments refuse with nothing journalled.
        # A login shell, as for v1, so the child resolves on the far user's PATH.
        command = wrap_login_shell(far_side_v2.launch_command(
            bundle, session_id, launch_id, prepared.instance, child_argv,
            cwd=cwd, policy_context=policy_context,
        ))
        stdin = far_side_v2.launch_input(secret)
    except far_side_v2.FarSideError as error:
        raise FarSideLaunchRefused(f"launch-{error.code}", session_id) from None
    record = HostRecord(
        session_id=session_id, port=0, host_pid=0, child_pid=0,
        host_version=host_version, protocol_version=host_record_v2.V2_PROTOCOL,
        created_at=time.time(), boundary=boundary,
        launch_id=launch_id, launch_secret=secret,
        launch_state=host_record_v2.LAUNCHING, endpoint=route,
        instance=dict(prepared.instance),
        instance_scope=far_side_v2.instance_scope(
            prepared.instance, private_pid_mode=_private_pid_mode(boundary, pinned),
        ),
        runtime_identity=pinned,
        p3_eligible=bool(pinned),
    )
    try:
        record = await _journal(journal, "reserve_launch", record)
    except HostIndexFenceError as refusal:
        if refusal.reason == "lock":
            raise FarSideLaunchRefused("reserve-lock", session_id) from None
        # Another launch stands (``reserved``, ``retiring``), the index cannot
        # be read, or a failed flush may still have left this record: the
        # session stays reserved until rediscovery settles what stands.
        raise FarSideLaunchPendingError(f"reserve-{refusal.reason}", session_id) from None
    except ValueError:
        raise FarSideLaunchRefused("reserve-invalid", session_id) from None
    # Journalled: from here on the record is kept, and the launch ends live,
    # pending or cancelled -- never in an error that suggests nothing ran.
    try:
        return await _run_journalled(
            transport, journal, record, command, stdin,
            config=config, endpoint_for=endpoint_for, runtime_identity=runtime_identity,
            launch_timeout=launch_timeout, inspect_timeout=inspect_timeout,
            forward_factory=forward_factory,
        )
    except (FarSideLaunchPendingError, asyncio.CancelledError):
        raise
    except Exception as error:  # noqa: BLE001 -- unproven, so pending
        log.warning(
            "far-side launch for %s failed after its intent (%s)",
            session_id, type(error).__name__,
        )
        raise FarSideLaunchPendingError("internal", session_id) from None


async def _run_journalled(
    transport: Any,
    journal: Any,
    record: HostRecord,
    command: str,
    stdin: bytes,
    *,
    config: Any,
    endpoint_for: Callable[[int, int], dict[str, Any]],
    runtime_identity: Callable[[], Awaitable[dict[str, Any]]],
    launch_timeout: float,
    inspect_timeout: float,
    forward_factory: Callable[[Any, int], Any] | None,
) -> LaunchedV2:
    """Steps 5-7 of section 6.1 for the journalled ``record``."""
    session_id, launch_id = record.session_id, record.launch_id
    try:
        rc, out, _err = await transport.run(command, timeout=launch_timeout, input_bytes=stdin)
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001 -- an exec failure proves nothing about the Host
        log.warning(
            "far-side launch exec failed for %s (%s)", session_id, type(error).__name__,
        )
        raise FarSideLaunchPendingError("launch-exec", session_id) from None
    outcome = far_side_v2.parse_launch(
        rc, out, launch_id=launch_id, boot_id=str(record.instance["boot_id"]),
    )
    if isinstance(outcome, far_side_v2.LaunchFailure):
        raise FarSideLaunchPendingError(f"launch-{outcome.code}", session_id)
    try:
        auth = far_side_v2.make_auth(record.launch_secret, session_id, launch_id)
        expected = outcome.expected_identity()
    except far_side_v2.FarSideError as error:
        raise FarSideLaunchPendingError(f"launch-{error.code}", session_id) from None

    if forward_factory is None:
        from ssh_manager import LocalForward

        forward_factory = LocalForward
    forward = forward_factory(config, outcome.port)
    try:
        try:
            local_port = await forward.establish()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 -- a forward failure proves nothing about the Host
            raise FarSideLaunchPendingError("forward", session_id) from None
        result = await far_side_client.inspect(
            "127.0.0.1", local_port, auth, expected, timeout=inspect_timeout,
        )
        state = result.get("state")
        if state != "responsive":
            raise FarSideLaunchPendingError(
                f"inspect-{state if isinstance(state, str) else 'invalid'}", session_id,
            )
        snapshot = result["snapshot"]
        p3_kept = record.p3_eligible and await runtime_identity() == record.runtime_identity
        child_pid = snapshot.get("child_pid")
        changes: dict[str, Any] = {
            "launch_state": host_record_v2.LIVE,
            "port": outcome.port,
            "host_pid": outcome.host_pid,
            "child_pid": child_pid if type(child_pid) is int
            and 0 <= child_pid <= far_side_v2.MAX_PID else 0,
            "host_start_ticks": outcome.host_start_ticks,
            "host_sid": outcome.host_sid,
            "host_generation": result["generation"],
            "endpoint": endpoint_for(outcome.port, local_port),
        }
        if record.p3_eligible and not p3_kept:
            # The venue restarted across the launch: never P3.
            changes["p3_eligible"] = False
            changes["runtime_identity"] = {}
        try:
            live = await _journal(journal, "advance_launch", session_id, launch_id, **changes)
        except HostIndexFenceError as refusal:
            raise FarSideLaunchPendingError(f"advance-{refusal.reason}", session_id) from None
        except ValueError:
            raise FarSideLaunchPendingError("advance-invalid", session_id) from None
    except BaseException as failure:
        raise await _release([forward.cancel], failure)  # noqa: B904 -- chained in _release
    log.info(
        "far-side Session Host v2 live: session=%s boundary=%s local=127.0.0.1:%d "
        "-> remote:%d", session_id, live.boundary, local_port, outcome.port,
    )
    return LaunchedV2(record=live, forward=forward, local_port=local_port, snapshot=snapshot)


async def spawn_v2(
    transport: Any,
    journal: Any,
    bundle: str,
    child_argv: list[str],
    *,
    boundary: str,
    cwd: str | None,
    session_id: str,
    policy_context: str | None,
    config: Any,
    reverse: list[str],
    relays: list[Any],
    relay_ports: list[int],
    preparation_relays: list[Any],
    runtime_identity: Callable[[], Awaitable[dict[str, Any]]],
    relay_probe: Callable[..., Callable[[], Awaitable[bool]]] | None,
    relay_ready_timeout: float,
) -> SpawnedHost:
    """The spawner's v2 launch: :func:`launch_v2`, then the credential relays.

    The relays start as for v1. ``relay_probe`` is set when a relay must be
    ready: one that is not keeps the ``live`` record, since the Host runs
    on and is not stopped here, so the launch is pending, never rolled back.
    """
    from .. import __version__
    from .endpoints import endpoint_from_ssh_config, wait_for_relay_serving

    extra: dict[str, Any] = {}
    get_extra = getattr(transport, "endpoint_extra", None)
    if callable(get_extra):
        extra = get_extra() or {}

    def endpoint_for(remote_port: int, local_port: int) -> dict[str, Any]:
        return endpoint_from_ssh_config(
            config, remote_port, local_port, kind=boundary,
            reverse_forwards=reverse, extra=extra,
        )

    launched = await launch_v2(
        transport, journal, bundle=bundle, session_id=session_id,
        child_argv=child_argv, boundary=boundary, config=config,
        endpoint_for=endpoint_for, runtime_identity=runtime_identity, cwd=cwd,
        policy_context=policy_context, host_version=__version__,
    )
    forward, record = launched.forward, launched.record
    started: list[Any] = []
    stopped: list[Any] = []
    try:
        for relay, relay_port in zip(relays, relay_ports, strict=True):
            try:
                if relay not in preparation_relays:
                    await relay.start()
                if relay_probe is not None:
                    await wait_for_relay_serving(
                        relay_probe(relay_port, fail_open=False), timeout=relay_ready_timeout,
                    )
            except Exception as start_error:
                if relay_probe is not None:
                    raise
                stopped.append(relay)
                outcome = await _release([relay.stop], start_error)
                if outcome is not start_error:
                    raise outcome from start_error
                log.warning(
                    "Credential relay supervisor failed to start for session %s "
                    "(boundary=%s); continuing auth-light", session_id, boundary,
                )
                continue
            started.append(relay)
    except BaseException as failure:
        error: BaseException = failure
        if isinstance(failure, Exception):
            log.warning(
                "credential relay for far-side session %s was not ready (%s)",
                session_id, type(failure).__name__,
            )
            # The Host runs on and keeps its live record: pending, not rolled back.
            error = FarSideLaunchPendingError("relay", session_id)
            error.__suppress_context__ = True
        holders = [r.stop for r in relays if not any(r is s for s in stopped)]
        raise await _release([*holders, forward.cancel], error)  # noqa: B904

    async def _refresh() -> None:
        await forward.refresh()

    return SpawnedHost(
        local_port=launched.local_port,
        host_pid=record.host_pid,
        child_pid=record.child_pid,
        protocol_version=record.protocol_version,
        boundary=boundary,
        endpoint=dict(record.endpoint),
        forward=forward,
        relay=started,
        runtime_identity=dict(record.runtime_identity),
        v2=record,
        _refresh=_refresh,
    )
