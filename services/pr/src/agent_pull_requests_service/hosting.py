"""Foreground lifetime and passive readiness; placement/supervision stay external."""

from __future__ import annotations

# Declare the real imported helper's type without hiding its admission decorator.
daemon_entrypoint: Callable[..., Callable[[_Entry], _Entry]]
from agent_procutil.daemon_instances import daemon_entrypoint

import asyncio
import json
import logging
import os
import signal
import threading
import time
import uuid
from pathlib import Path
from types import FrameType
from typing import Any, Callable, TypedDict, TypeVar

from agent_pull_requests.watch_service import WatchService
from agent_pull_requests.watch_replay_store import ReplayStore
from agent_pull_requests.workspace_operations import WorkspaceOperations
from fleet_manager.credential_references import load_service_credentials
from fleet_manager.gateway_service_handler import RequestDisconnected

from .config import HostConfig, WorkspaceConfig
from .local_config import LocalHostConfig

ServiceConfig = HostConfig | LocalHostConfig

_Entry = TypeVar("_Entry", bound=Callable[..., object])


class _NativeReadSelection(TypedDict, total=False):
    native_read_concurrency: int
    native_read_burst_limit: int
    native_read_pacing_seconds: float


class _StaleRemindersSelection(TypedDict, total=False):
    stale_reminders: dict[str, Any]


class UnsettledService:
    """Retain this exact writer and its recoverable work until close succeeds."""

    def __init__(self, service: WatchService, timeout: float) -> None:
        self.service, self.timeout = service, timeout

    async def settle(self) -> None:
        while self.service.status()["writer_held"]:
            try:
                await self.service.close(timeout=self.timeout)
            except (Exception, asyncio.CancelledError):
                # A failed bounded close is not evidence that disk work stopped.
                logging.getLogger(__name__).warning(
                    "PR service cleanup unconfirmed; original writer custody retained",
                )
                await asyncio.sleep(min(1, self.timeout))


async def _join_settlement(task: asyncio.Task[None]) -> None:
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    await task
    if interrupted:
        raise asyncio.CancelledError


class LaunchScope:
    """The explicitly launched local process, not a synthetic fleet permit.

    The supervisor owns launch/withdrawal. This guard bounds local transactions;
    the actual Gateway and credential worker separately authorize remote work.
    It never parses token claims or grants placement from a role declaration.
    """

    def __init__(self, operation_seconds: int) -> None:
        self.pid = os.getpid()
        self.stopping = threading.Event()
        self.operation_seconds = operation_seconds

    def check(self) -> None:
        if self.stopping.is_set() or os.getpid() != self.pid:
            raise RequestDisconnected()

    def deadline(self) -> int:
        self.check()
        return int(time.time()) + self.operation_seconds


def _publish(path: Path, status: dict[str, Any]) -> bool:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(status, stream, allow_nan=False)
            stream.flush()
        try:
            os.replace(temporary, path)
        except PermissionError as error:
            if os.name != "nt" or getattr(error, "winerror", None) not in {5, 32}:
                raise
            # A Windows health reader can deny rename/delete sharing. Leave the
            # prior observation to expire, rather than stopping the writer.
            return False
        return True
    finally:
        temporary.unlink(missing_ok=True)


def ready(path: Path, *, now: float | None = None) -> bool:
    """Read a bounded-age local observation, never an activation/ownership receipt."""
    try:
        if not path.is_absolute() or path.is_symlink():
            return False
        with path.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            return False
        from agent_pull_requests.watch_replay_store import json_object

        value = json_object(raw)
        instant = time.time() if now is None else now
        return bool(
            value.get("schema") == "agent-pull-requests.service-status"
            and type(value.get("version")) is int and value["version"] == 1
            and value.get("ready") is True
            and type(value.get("observed_at")) is int
            and type(value.get("expires_at")) is int
            and value["observed_at"] <= instant < value["expires_at"]
            and 0 < value["expires_at"] - value["observed_at"] <= 3
        )
    except (OSError, ValueError, UnicodeError, RecursionError):
        return False


async def run(config: ServiceConfig, *, stop: asyncio.Event | None = None) -> None:
    """Start only while the caller has not already withdrawn the request."""
    if stop is not None and stop.is_set():
        return
    if isinstance(config, LocalHostConfig) and config.reviewer_actions:
        from .read_logging import reviewer_reads
        with reviewer_reads():
            await _run_service(config, stop=stop)
    else:
        await _run_service(config, stop=stop)


async def _workspace_operations(
    config: ServiceConfig, workspace: WorkspaceConfig, store: ReplayStore,
    scope: LaunchScope, stop: asyncio.Event,
) -> dict[tuple[str, str], WorkspaceOperations] | None:
    pending = asyncio.create_task(asyncio.to_thread(
        workspace.operations, store, scope.check, config.operation_seconds,
    ))
    stopped = asyncio.create_task(stop.wait())
    try:
        done, _ = await asyncio.wait({pending, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if stopped in done:
            scope.stopping.set()
            return None
        return pending.result()
    finally:
        if not pending.done():
            scope.stopping.set()
            stop.set()

        async def settle() -> None:
            try:
                # Cancellation cannot abandon the synchronous native cleanup owner.
                await asyncio.gather(pending, return_exceptions=True)
            finally:
                stopped.cancel()
                await asyncio.gather(stopped, return_exceptions=True)

        await _join_settlement(asyncio.create_task(settle()))


@daemon_entrypoint(
    "agent-pull-requests-service", source=__file__, purpose="production",
)
async def _run_service(config: ServiceConfig, *, stop: asyncio.Event | None = None) -> None:
    """Adopt existing state, then own exactly the existing WatchService lifetime."""
    stop = stop if stop is not None else asyncio.Event()
    if stop.is_set():
        return
    scope = LaunchScope(config.operation_seconds)
    loop = asyncio.get_running_loop()
    previous = {}

    def withdraw(_signal: int | None = None, _frame: FrameType | None = None) -> None:
        scope.stopping.set()
        loop.call_soon_threadsafe(stop.set)

    try:
        for selected in (signal.SIGINT, signal.SIGTERM):
            previous[selected] = signal.signal(selected, withdraw)
    except ValueError:
        # Embedding off the main thread supplies its own stop event.
        for selected, handler in previous.items():
            signal.signal(selected, handler)
        previous.clear()

    try:
        await _serve(config, scope, stop)
    finally:
        scope.stopping.set()
        stop.set()
        for selected, handler in previous.items():
            signal.signal(selected, handler)


async def _serve(config: ServiceConfig, scope: LaunchScope, stop: asyncio.Event) -> None:
    store = config.store()
    workspaces = await _workspace_operations(config, config.workspaces, store, scope, stop) if (
        config.workspaces is not None
    ) else None
    if stop.is_set():
        return
    scope.check()
    report_options: dict[str, Any] = {}
    if config.reports is not None:
        report_options = {
            "reports": config.reports.readers(config.operation_seconds),
            "response_limit": config.reports.response_bytes,
        }
    if isinstance(config, HostConfig) and config.workspaces and config.workspaces.retained_active_reviews:
        from .terminal import active_review_core
        from agent_pull_requests.workspace_retained_review import RESPONSE_BYTES
        active_review_core()
        report_options["response_limit"] = max(report_options.get("response_limit", 0), RESPONSE_BYTES)
    if isinstance(config, LocalHostConfig):
        native_options: _NativeReadSelection = {}
        if config.native_read_concurrency is not None:
            native_options["native_read_concurrency"] = config.native_read_concurrency
        if config.native_read_burst_limit is not None:
            native_options["native_read_burst_limit"] = config.native_read_burst_limit
        if config.native_read_pacing_seconds is not None:
            native_options["native_read_pacing_seconds"] = config.native_read_pacing_seconds
        stale_options: _StaleRemindersSelection = (
            {"stale_reminders": config.repositories.stale_reminders_map}
            if config.repositories.stale_reminders else {}
        )
        service = WatchService(
            store, fleet=None, gateway=None, slot=None,
            bindings=config.bindings, observations=config.observations,
            gateway_origin=None, access_token_callback=None, proof_key=None,
            authority=scope.deadline, checkpoint=scope.check, interval=config.interval,
            local_socket=config.repositories.socket_path, local_peers=config.repositories.peers,
            operation_seconds=config.operation_seconds,
            **({
                "filter_definitions": config.repositories.definitions,
                "filter_sponsors": config.repositories.sponsors,
            } if config.filtered else {}),
            **stale_options,
            **native_options,
        )
    else:
        credentials = load_service_credentials(
            proof_key_file=config.proof_key_file, access_token_file=config.access_token_file,
        )
        service = WatchService(
            store, fleet=config.fleet, gateway=config.gateway, slot=config.slot,
            bindings=config.bindings, observations=config.observations,
            gateway_origin=config.gateway_origin, access_token_callback=credentials.access_token,
            proof_key=credentials.proof_key, authority=scope.deadline, checkpoint=scope.check,
            gateway_ca=str(config.gateway_ca) if config.gateway_ca else None,
            interval=config.interval, workspaces=workspaces, **report_options,
        )

    async def observe() -> None:
        while True:
            if stop.is_set():
                scope.stopping.set()
            status = service.status()
            if status["writer_held"]:
                instant = int(time.time())
                _publish(config.status_path, {
                    "schema": "agent-pull-requests.service-status", "version": 1,
                    **status, "ready": status["ready"] and not stop.is_set(),
                    "observed_at": instant, "expires_at": instant + 3,
                })
            await asyncio.sleep(1)

    master_server: Any = None
    master_thread: threading.Thread | None = None
    if isinstance(config, LocalHostConfig) and config.http_master is not None:
        from .http_master import HttpMasterServer, LocalSocketReader
        from .local_client import LocalClient

        if hasattr(os, "getuid"):
            serving_uid = os.getuid()
            peer_principals = {uid: principal for uid, principal in config.repositories.peers}
            serving_principal = peer_principals.get(serving_uid)
            if serving_principal is None:
                raise ValueError(
                    f"http_master serving uid {serving_uid} is not an admitted local repository peer"
                )
            principal_targets = {
                b.target for b in config.repositories.bindings if b.principal == serving_principal
            }
            missing_targets = [t for t in config.http_master.targets if t not in principal_targets]
            if missing_targets:
                raise ValueError(
                    f"http_master serving principal {serving_principal!r} lacks binding(s) for: "
                    f"{', '.join(missing_targets)}"
                )
        master_cfg = config.http_master.build(namespace=config.namespace)
        sock_path = config.repositories.socket_path
        ns = config.namespace
        master_server = HttpMasterServer(
            master_cfg,
            lambda target: LocalSocketReader(LocalClient(sock_path, ns, target)),
        )
        master_thread = threading.Thread(
            target=master_server.serve_forever,
            name="agent-pull-requests-http-master",
            daemon=True,
        )
        master_thread.start()

    observer = asyncio.create_task(observe())
    owner = asyncio.create_task(service.run(stop, drain_timeout=config.drain_timeout))
    try:
        done, _ = await asyncio.wait({owner, observer}, return_when=asyncio.FIRST_COMPLETED)
        if observer in done:
            await observer
        await asyncio.shield(owner)
    finally:
        scope.stopping.set()
        stop.set()
        master_settled = True

        async def settle() -> None:
            nonlocal master_settled
            try:
                if master_server is not None:
                    master_settled = bool(await asyncio.to_thread(master_server.close))
                if master_thread is not None:
                    await asyncio.to_thread(master_thread.join, 5.0)
            finally:
                try:
                    await asyncio.gather(owner, return_exceptions=True)
                    await UnsettledService(service, config.drain_timeout).settle()
                finally:
                    observer.cancel()
                    await asyncio.gather(observer, return_exceptions=True)

        # Task completion can be a bounded-drain failure, not writer settlement.
        await _join_settlement(asyncio.create_task(settle()))
        if not master_settled:
            raise RuntimeError("http_master failed to settle cleanly before shutdown timeout")
