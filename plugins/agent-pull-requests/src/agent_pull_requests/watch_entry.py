"""Governed on-demand entry, private discovery and the reserved passive process."""

from __future__ import annotations

from agent_procutil.daemon_instances import DaemonInstanceSpec, daemon_entrypoint
from pathlib import Path

import argparse
import os
import socket
import sys
from typing import Any
from uuid import uuid4

from agent_procutil import spawn_daemon
from work_coalescing_singleton.client import DaemonUnavailable, request
from zdd.cutover import CutoverResult
from zdd.cutover_lock import CutoverLock

from .watch_control import WatchControlClient, WatchControlOwner, WatchControlServer
from .watch_custody import endpoint_tuple
from .watch_driver import WatchDriver
from .watch_daemon import Fetch, NativeFetch
from .watch_invocation import WatchInvocation
from .watch_journal import WatchJournal, _regular_bytes, _target_selection, read_known_owner
from .watch_runtime import WatchInstance
from .watch_retirement import WatchRetirement
from .watch_transition_active import preflight_watch_state


def _client(invocation: WatchInvocation, document: dict[str, Any], role: str) -> WatchControlClient:
    installation = invocation.fresh_installation()
    if document[role] is None or document["endpoints"][role] is None:
        raise PermissionError("watch owner discovery has no private endpoint custody")
    instance = WatchInstance.from_evidence(document[role], installation, environment={})
    return WatchControlClient(
        endpoint=endpoint_tuple(document["endpoints"][role]), instance=instance,
        installation=invocation.fresh_installation,
        transaction=lambda: (document["transactionId"], document["authorization"]),
    )


def dial(invocation: WatchInvocation) -> tuple[str, int, str] | None:
    invocation.require_current()
    installation = invocation.fresh_installation()
    try:
        document = read_known_owner(installation, environment={})
    except FileNotFoundError:
        if _regular_bytes(installation.run_root / "active.json") is not None:
            raise PermissionError("watch native route has no attributable owner journal")
        return None
    if document["phase"] not in {"committed", "complete", "rolled-back"}:
        return None
    from .watch_withdrawal import _require_selection, read, require_withdrawn_route

    withdrawal = read(installation, document)
    if withdrawal is not None:
        if withdrawal["phase"] == "complete":
            _require_selection(installation, withdrawal, withdrawn=True)
            from zdd import routing

            table = routing.read_table(installation.run_root, strict=True)
            if table is None:
                raise PermissionError("watch withdrawn route is unavailable")
            require_withdrawn_route(installation, table, probe_writer=True)
        return None
    role = "predecessor" if document["phase"] == "rolled-back" else "successor"
    if document[role] is None:
        return None
    if role == "successor":
        _target_selection(installation, document)
    else:
        from .watch_rollback import require_rollback_selection

        require_rollback_selection(installation, document)
    client = _client(invocation, document, role)
    health = client.health()
    if not all(health.get(key) is True for key in (
        "writerHeld", "readReady", "effectsEnabled",
    )):
        return None
    return client._endpoint


def _port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def call(
    invocation: WatchInvocation, kind: str, payload: dict[str, Any], *, boot: bool,
) -> dict[str, Any]:
    endpoint = dial(invocation)
    if endpoint is None and boot:
        ensure(invocation)
        endpoint = dial(invocation)
    if endpoint is None:
        return {"error": "no committed installation-local watch owner"}
    timeout = 27.0 if kind == "register" and payload.get("worktrees_command") else 5.0
    try:
        return request(
            *endpoint, kind=kind, key=uuid4().hex, payload=payload,
            request_deadline_s=timeout, completion_timeout_s=timeout,
        )
    except DaemonUnavailable:
        result: dict[str, Any] = {
            "error": "installation-local watch request completion is unconfirmed",
        }
        if kind == "register":
            result["ambiguous_registration"] = True
        elif kind == "unregister":
            result["ambiguous_cancellation"] = True
        return result


def incumbent(
    invocation: WatchInvocation, guard: CutoverLock, *, timeout: float,
) -> WatchControlClient | None:
    """Resolve terminal custody under the caller's whole-transaction guard."""
    guard.require_owned()
    installation = invocation.fresh_installation()
    if not os.path.lexists(installation.run_root / "watch-owner-transaction.json"):
        from .watch_custody import require_absent

        if _regular_bytes(installation.run_root / "active.json") is not None:
            raise PermissionError("watch native route has no attributable owner journal")
        require_absent(installation)
        return None
    document = read_known_owner(installation, environment={})
    from .watch_withdrawal import finish, read

    if read(installation, document) is not None:
        finish(invocation, guard, document, timeout=timeout)
        return None
    if document["installation"] == installation.evidence():
        previous = WatchJournal.recover(installation, guard, environment={})
        document = previous._current()
        if document["phase"] not in {"complete", "rolled-back"}:
            from .watch_recovery import reconcile

            reconcile(previous, timeout=timeout)
            document = previous._current()
        previous.archive()
    if document["phase"] == "complete":
        _target_selection(installation, document)
    else:
        from .watch_rollback import require_rollback_selection

        require_rollback_selection(installation, document)
    role = "successor" if document["phase"] == "complete" else "predecessor"
    if document[role] is None:
        return None
    client = _client(invocation, document, role)
    health = client.health()
    if not all(health.get(key) is True for key in (
        "writerHeld", "readReady", "effectsEnabled",
    )):
        raise PermissionError("watch incumbent is not a verified active writer")
    return client


def _inherited_master_config(
    invocation: WatchInvocation, *, timeout: float,
) -> str | None:
    try:
        endpoint = dial(invocation)
    except Exception:
        return None
    if endpoint is None:
        return None
    try:
        health = request(
            *endpoint, kind="health", key=uuid4().hex, payload={},
            request_deadline_s=min(5.0, timeout), completion_timeout_s=min(5.0, timeout),
        )
    except DaemonUnavailable:
        return None
    value = health.get("masterConfig")
    return value if isinstance(value, str) and value else None


def run_target(
    journal: WatchJournal, invocation: WatchInvocation, *, poll_interval: float, timeout: float,
    master_config: str | None = None,
) -> CutoverResult:
    effective_master = (
        master_config
        if master_config is not None
        else _inherited_master_config(invocation, timeout=timeout)
    )

    def spawn(port: int, instance_id: str) -> Any:
        invocation.require_current()
        installation = invocation.fresh_installation()
        environment = dict(os.environ)
        environment.update(
            COPILOT_EXTENSIONS_CONTEXT=str(installation.receipt),
            AGENT_RT_ROOT=str(installation.plugin_root),
            COPILOT_PLUGIN_ROOT=str(installation.payload_root),
        )
        argv = [
            sys.executable, "-I", "-m", "agent_pull_requests", "serve",
            "--passive-instance", instance_id, "--port", str(port),
            "--poll-interval", str(poll_interval),
        ]
        if effective_master is not None:
            argv.extend(["--master-config", effective_master])
        return spawn_daemon(
            argv,
            cwd=invocation.runtime.runtime_root,
            instance=DaemonInstanceSpec(
                "agent-pull-requests", invocation.runtime.runtime_root, Path(__file__).resolve(),
            ),
            log_path=installation.run_root / "watch-owner.log",
            env=environment, console_children=True,
        )

    return WatchDriver(
        journal, spawn=spawn, pick_free_port=_port, timeout=timeout,
    ).run()


def ensure(
    invocation: WatchInvocation, *, restart: bool = False,
    poll_interval: float = 30.0, timeout: float = 120.0,
    master_config: str | None = None,
) -> bool:
    """Ensure an owner is ready; report whether guarded discovery found one."""
    invocation.require_current()
    installation = invocation.fresh_installation()
    from .master_cli import effective_master_config_path
    from .watch_transition_fresh import bootstrap_fresh_isolated_root, has_pending_fresh_bootstrap

    effective_master = effective_master_config_path(
        explicit=master_config, state_root=installation.state_root,
    )
    if not has_pending_fresh_bootstrap(installation.state_root, installation=installation):
        preflight_watch_state(installation.state_root, installation=installation)
    with installation.transaction(timeout=timeout, environment={}) as guard:
        invocation.require_current()
        if not os.path.lexists(installation.run_root / "watch-owner-transaction.json"):
            bootstrap_fresh_isolated_root(
                installation.state_root, installation=installation, guard=guard,
            )
        preflight_watch_state(installation.state_root, installation=installation, guard=guard)
        owner = incumbent(invocation, guard, timeout=timeout)
        incumbent_master = (
            None if owner is None else owner.health(timeout=timeout).get("masterConfig")
        )
        if owner is not None and not restart and owner.instance.runtime == invocation.runtime:
            if master_config is not None and incumbent_master != effective_master:
                raise PermissionError(
                    "running watch owner uses a different master configuration; "
                    "run 'agent-pull-requests restart' or stop it first"
                )
            return True
        if master_config is None and effective_master is None and isinstance(incumbent_master, str):
            effective_master = effective_master_config_path(explicit=incumbent_master)
        manifest = _regular_bytes(installation.plugin_root / "deploy-manifest.json")
        if manifest is None:
            raise PermissionError("watch selected runtime has no completed deployment manifest")
        journal = WatchJournal.begin(
            installation, guard, target=invocation.runtime, target_manifest=manifest,
            predecessor=None if owner is None else owner.instance, environment={},
        )
        result = (
            run_target(
                journal, invocation, poll_interval=poll_interval, timeout=timeout,
                master_config=effective_master,
            )
            if effective_master is not None
            else run_target(journal, invocation, poll_interval=poll_interval, timeout=timeout)
        )
        if not result.ok or journal._document["phase"] != "complete":
            raise RuntimeError("watch startup rolled back; no new owner was committed")
        return owner is not None


def stop(invocation: WatchInvocation, *, timeout: float = 120.0) -> bool:
    """Stop only the attributable installation owner; never enter legacy shutdown."""
    from .watch_withdrawal import finish

    invocation.require_current()
    installation = invocation.fresh_installation()
    with installation.transaction(timeout=timeout, environment={}) as guard:
        owner = incumbent(invocation, guard, timeout=timeout)
        if owner is None:
            return False
        document = read_known_owner(installation, environment={})
        finish(invocation, guard, document, client=owner, timeout=timeout)
        return True


@daemon_entrypoint(
    "agent-pull-requests", source=__file__, purpose="production",
    runtime_root=lambda invocation, *args, **kwargs: invocation.runtime.runtime_root,
)
def serve_passive(
    invocation: WatchInvocation, args: argparse.Namespace, *, fetch: Fetch,
    native_fetch: NativeFetch | None = None,
    master_config: str | None = None,
) -> int:
    if not args.passive_instance or not 0 < args.port <= 65535:
        raise PermissionError("watch passive entry requires its reserved instance and port")
    owner = WatchControlOwner(
        invocation, fetch=fetch, poll_interval=args.poll_interval,
        instance_id=args.passive_instance,
        native_fetch=native_fetch,
        master_config=master_config,
    )
    writer = owner.writer
    with WatchRetirement(close_owner=lambda: writer.close(timeout=5.0)) as retirement:
        server = WatchControlServer(owner.compute, on_idle=None, bind_port=args.port)
        retirement.server = server
        server.start()
        owner.publish_launch(server)
        owner.wait_for_shutdown()
    return 0
