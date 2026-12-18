"""Installer-driven status-monitor cutover helpers."""

from __future__ import annotations

from agent_procutil.daemon_instances import DaemonInstanceSpec

import json
import os
import socket
import socketserver
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

from agent_procutil import spawn_daemon, windowless_python, windowless_python_env
from single_instance_lease import AlreadyRunningError, SingleInstance
from zdd import breadcrumb, routing
from zdd.cutover import CutoverError, CutoverOrchestrator

from . import locks, status_monitor_tokens
from . import status_monitor_recovery_contract as guarded_recovery
from .status_monitor_drain import DrainTrace
from .status_monitor_python import direct_monitor_python
from .status_monitor_control_frames import handle_control_request
from .status_monitor_health import env_timeout as _env_timeout

_BIND = "127.0.0.1"
_READ_TIMEOUT_S = 5.0
_CUTOVER_LOCK_TIMEOUT_S = 300.0
PREPARED_PORT_BUSY_EXIT = 75
_BUSY_SUCCESSOR_PORT = "status monitor successor exited before binding: address already in use"
_PREPARATION_PROBE_TIMEOUT_S = 0.5
# Legacy action name retained as a string constant for control-client framing tests;
# the resident handoff-prompt-receipt handler and backend are retired (#16238).
RECEIPT_ACTION = "handoff-prompt-receipt"

_DEFAULT_HEALTH_TIMEOUT_S = _env_timeout("AGENT_WORKTREES_STATUS_MONITOR_HEALTH_TIMEOUT", 60.0)
_DEFAULT_DRAIN_TIMEOUT_S = _env_timeout("AGENT_WORKTREES_STATUS_MONITOR_DRAIN_TIMEOUT", 300.0)


def routing_dir(runtime_home: Path | None = None) -> Path:
    if runtime_home is None:
        from . import status_monitor_runtime as smr

        runtime_home = smr._aw_runtime_home()
    return Path(runtime_home) / "status-monitor-routing"


def pick_free_port(bind: str = _BIND) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((bind, 0))
        return int(sock.getsockname()[1])


def control_token_path(runtime_home: Path | None = None) -> Path:
    return (runtime_home if runtime_home is not None else routing_dir().parent) / "status-monitor-control.token"


def read_control_token(runtime_home: Path | None = None) -> str | None:
    return status_monitor_tokens.read_token(control_token_path(runtime_home))


def load_or_create_control_token(runtime_home: Path | None = None) -> str:
    return status_monitor_tokens.load_or_create_token(control_token_path(runtime_home))


class _ControlServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, address: tuple[str, int], handler: type[socketserver.BaseRequestHandler], *, owner: ControlServer, token: str) -> None:
        self.owner = owner
        self.token = token
        super().__init__(address, handler)

    def process_request(self, request: Any, client_address: Any) -> None:
        self.owner._on_request_accepted()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.owner._on_request_finished()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.owner._on_request_finished()


class _ControlHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        handle_control_request(self, read_timeout_s=_READ_TIMEOUT_S)


class ControlServer:
    """Loopback control plane for the resident status-monitor."""

    def __init__(
        self,
        handle: Callable[[str, dict[str, Any]], dict[str, Any]],
        *,
        port: int | None = None,
        token: str | None = None,
        stream_handle: Callable[..., Any] | None = None,
    ):
        self._handle = handle
        self.stream_handle = stream_handle
        self._active_handlers = 0
        self._current_read_handlers: dict[str, int] = {}
        self._active_handlers_lock = threading.Lock()
        self.token = token or load_or_create_control_token()
        bind = (_BIND, int(port) if port is not None else 0)
        self.server = _ControlServer(bind, _ControlHandler, owner=self, token=self.token)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            name="agent-worktrees-status-monitor-control",
            daemon=True,
        )

    def start(self) -> None:
        self.thread.start()

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)

    def handle(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._handle(action, payload)

    def _on_request_accepted(self) -> None:
        with self._active_handlers_lock:
            self._active_handlers += 1

    def _on_request_finished(self) -> None:
        with self._active_handlers_lock:
            self._active_handlers -= 1

    def active_handler_count(self) -> int:
        with self._active_handlers_lock:
            return self._active_handlers

    def _on_current_read_started(self, action: str = "worktrees-read") -> None:
        with self._active_handlers_lock:
            self._current_read_handlers[action] = self._current_read_handlers.get(action, 0) + 1

    def _on_current_read_finished(self, action: str = "worktrees-read") -> None:
        with self._active_handlers_lock:
            self._current_read_handlers[action] -= 1

    def current_read_count(self, action: str = "worktrees-read") -> int:
        with self._active_handlers_lock:
            return self._current_read_handlers.get(action, 0)


class ControlClient:
    """Small JSON-line client for the status-monitor control surface."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None = None,
        config_dir: Path | None = None,
        timeout: float = 5.0,
        transition_custody: ExitStack | None = None,
        guarded_predecessor: guarded_recovery.GuardedPredecessor | None = None,
    ):
        parsed = urlparse(base_url)
        if parsed.scheme not in ("http", "") or not parsed.hostname or parsed.port is None:
            raise ValueError(f"invalid status-monitor control URL: {base_url!r}")
        self.host = parsed.hostname
        self.port = int(parsed.port)
        self.base_url = base_url
        self.token = token or load_or_create_control_token()
        self.config_dir = Path(config_dir) if config_dir is not None else None
        self.timeout = timeout
        self.transition_custody = transition_custody
        self.guarded_predecessor = guarded_predecessor

    def _request(
        self, action: str, payload: dict[str, Any] | None = None, *,
        max_response_bytes: int | None = None, total_timeout: float | None = None,
        read_timeout: float | None = None,
    ) -> dict[str, Any]:
        envelope = {"version": 1, "token": self.token, "action": action, "payload": payload or {}}
        if action in {"agenda-read", "agenda-publish"}:
            from .agenda_contract import encode

            body = encode(envelope).encode("utf-8") + b"\n"
        else:
            body = json.dumps(envelope, separators=(",", ":")).encode("utf-8") + b"\n"
        deadline = None if total_timeout is None else time.monotonic() + total_timeout

        def remaining(cap: float) -> float:
            budget = cap if deadline is None else min(cap, deadline - time.monotonic())
            if budget <= 0:
                raise TimeoutError("status-monitor request deadline exceeded")
            return budget

        with socket.create_connection((self.host, self.port), timeout=remaining(self.timeout)) as sock:
            sock.settimeout(remaining(self.timeout))
            sock.sendall(body)
            sock.settimeout(remaining(self.timeout))
            sock.shutdown(socket.SHUT_WR)
            chunks = []
            size = 0
            while True:
                sock.settimeout(remaining(self.timeout if read_timeout is None else read_timeout))
                chunk = sock.recv(65536)
                if not chunk:
                    break
                size += len(chunk)
                if max_response_bytes is not None and size > max_response_bytes:
                    raise ValueError("status-monitor response exceeds the point-read bound")
                chunks.append(chunk)
                if chunk.endswith(b"\n"):
                    break
        buf = b"".join(chunks)
        if action in {"agenda-read", "agenda-publish"}:
            from .agenda_contract import decode

            response = decode(buf)
        elif action == guarded_recovery.ACTION:
            response = guarded_recovery.decode_response(buf)
        else:
            response = json.loads(buf.decode("utf-8"))
        result = response.get("result")
        if not isinstance(result, dict):
            raise ValueError("status-monitor control response missing result")
        return result

    def health(self) -> dict[str, Any]:
        return self._request("health")

    def worktrees_read(self, payload: dict[str, Any]) -> dict[str, Any]:
        from .worktrees_runtime import READ_ACTION
        from .worktrees_projection import MAX_ROW_BYTES

        point = bool(payload.get("worktree_id") or payload.get("codename"))
        return self._request(
            READ_ACTION, payload,
            max_response_bytes=MAX_ROW_BYTES + 16384 if point else None,
            total_timeout=self.timeout,
        )

    def repositories_read(self, payload: dict[str, Any]) -> dict[str, Any]:
        from .repository_map import MAX_RESPONSE_BYTES, READ_ACTION

        return self._request(
            READ_ACTION, payload, max_response_bytes=MAX_RESPONSE_BYTES,
            total_timeout=self.timeout,
        )

    def drain(self, *, timeout: float, poll: float, force: bool) -> dict[str, Any]:
        with ExitStack() as local_custody:
            return self._drain(timeout, poll, force, self.transition_custody or local_custody)

    def _drain(self, timeout: float, poll: float, force: bool, custody: ExitStack) -> dict[str, Any]:
        trace = DrainTrace(
            self.config_dir or routing_dir(), role="client", port=self.port,
            timeout=timeout, poll=poll, rpc_timeout=self.timeout, force=force,
        )
        active: routing.Endpoint | None
        with trace.stage("select-successor"):
            if self.guarded_predecessor is not None:
                if self.config_dir is None:
                    raise guarded_recovery.RecoveryUnavailable("missing-route-context")
                active = guarded_recovery.active_endpoint(self.config_dir)
            else:
                active = (
                    routing.read_active_endpoint(self.config_dir, verify_listener=False)
                    if self.config_dir is not None else None
                )
        if self.guarded_predecessor is not None:
            self.guarded_predecessor.require_target(self.base_url)
            if active != self.guarded_predecessor.route:
                raise guarded_recovery.RecoveryUnavailable("predecessor-route-changed")
        elif active is not None and active.base_url != self.base_url:
            with trace.stage("promote-successor"):
                promoted = ControlClient(
                    active.base_url, token=self.token,
                    config_dir=self.config_dir, timeout=self.timeout,
                ).promote()
                if not promoted.get("adopted"):
                    detail = promoted.get("error")
                    suffix = f": {detail}" if detail else ""
                    raise ValueError(f"status-monitor successor refused promotion{suffix}")
                from .runtime_monitor_demand import retain_transition_demand

                if self.config_dir is not None and active.pid is not None:
                    custody.enter_context(retain_transition_demand(self.config_dir.parent, active.pid))
        with trace.stage("request-predecessor"):
            result = self._request(
                "drain", {"timeout": timeout, "poll": poll, "force": force},
                read_timeout=max(self.timeout, timeout + 5.0),
            )
        trace.emit(
            "response", "ok" if result.get("drained") else "fail",
            reasons=result.get("busy_sessions"), receipt=result,
        )
        return result

    def undrain(self) -> dict[str, Any]:
        if self.guarded_predecessor is not None:
            return self.guarded_predecessor.undrain(self)
        return self._request("undrain")

    def shutdown(self) -> dict[str, Any]:
        if self.guarded_predecessor is None:
            return self._request("shutdown")
        from zdd import process_exit

        predecessor = self.guarded_predecessor
        predecessor.require_target(self.base_url)
        deadline = time.monotonic() + min(self.timeout, 30.0)
        with process_exit.open_process(
            predecessor.receiver.pid, predecessor.receiver.process_start_time,
        ) as reference:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise guarded_recovery.RecoveryUnavailable("retirement-deadline-expired")
            result = self._request("shutdown", read_timeout=remaining, total_timeout=remaining)
            if not isinstance(result, dict) or result.get("shutdown") is not True:
                raise guarded_recovery.RecoveryUnavailable("retirement-not-accepted")
            if not reference.wait(max(0.0, deadline - time.monotonic())):
                raise guarded_recovery.RecoveryUnavailable("retirement-exit-unconfirmed")
        return {**result, "retired": True}

    def adopt_relay(self) -> dict[str, Any]:
        return self.promote()

    def promote(self) -> dict[str, Any]:
        return self._request("promote")


MONITOR_LOG_NAME = "status-monitor.log"


def monitor_log_path(cwd: str) -> Path:
    """Where a resident monitor generation appends its stdout/stderr.

    ``<install root>/logs/status-monitor.log``. When the install root is not
    materialized yet the daemon runs from HOME; its log is then a hidden file
    in that (owner-only) directory, never a predictable name in a shared temp
    directory that another user could pre-create.
    """
    home = os.path.normcase(os.path.expanduser("~"))
    if os.path.normcase(os.path.abspath(cwd)) == home:
        return Path(os.path.abspath(cwd)) / f".agent-worktrees-{MONITOR_LOG_NAME}"
    return Path(os.path.abspath(cwd)) / "logs" / MONITOR_LOG_NAME


def spawn_monitor(argv: list[str], env: dict[str, str], *, console_children: bool) -> Any:
    """Use ``spawn_daemon`` from the install root (``_daemon_cwd``).
    Escape the caller's kill-on-close Job and append stdout/stderr to
    :func:`monitor_log_path`. If breakaway is forbidden, refuse rather than
    starting a monitor that would die with its caller.
    """
    from . import config as cfg, status_monitor_runtime as smr

    cwd = smr._daemon_cwd()
    command = argv
    if "-B" not in argv[1:]:
        import agent_procutil

        python_cache_args = getattr(agent_procutil, "python_cache_policy_args", lambda *a, **k: ["-B"])
        command = [argv[0], *python_cache_args(
            os.path.abspath(cfg.install_dir()),
            runtime=env.get("__PYVENV_LAUNCHER__", argv[0]),
        ), *argv[1:]]
    return spawn_daemon(
        command,
        cwd=cwd, log_path=monitor_log_path(cwd), env=env,
        instance=DaemonInstanceSpec(
            "agent-worktrees-status-monitor", Path(cwd), Path(__file__).resolve(),
        ),
        console_children=console_children,
        display="agent_worktrees " + " ".join(argv[3:5]),
    )


def spawn_passive(runtime_python: str, *, port: int) -> Any:
    from . import app_footprint, status_monitor_runtime as smr

    runtime_python = app_footprint.normalize_short_windows_path(runtime_python)
    child_env = smr._daemon_environment()
    child_env["AGENT_WORKTREES_STATUS_MONITOR_ROUTING_DIR"] = str(routing_dir())
    argv = [
        runtime_python,
        "-m",
        "agent_worktrees",
        "status-monitor",
        "--passive",
        "--control-port",
        str(port),
    ]
    from .runtime_monitor_launch import preparation_environment, retained_monitor_argv
    preparation_environment(routing_dir(), child_env)  # type: ignore[no-untyped-call]
    argv = retained_monitor_argv(argv)
    if os.name == "nt":
        argv[0], extra_env = direct_monitor_python(runtime_python)
    else:
        argv[0] = windowless_python(runtime_python)
        extra_env = windowless_python_env(runtime_python)
    child_env.update(extra_env)
    # Windows: periodic console children inherit one hidden console tree.
    return spawn_monitor(argv, child_env, console_children=os.name == "nt")


def _monitor_control_url_from_route() -> str | None:
    endpoint = routing.read_active_endpoint(routing_dir())
    if endpoint is None:
        return None
    return str(endpoint.base_url)


def _monitor_lock_is_live() -> bool:
    from . import status_monitor_runtime as smr

    return locks.lock_is_live(locks.read_lock(smr._monitor_lock_path()))


def routed_monitor_identity(
    runtime_home: Path | None = None, *, require_async_retirement: bool = False,
) -> tuple[int, str, str | None] | None:
    """Authenticate a stable routed owner before installer retention or cutover."""
    from .runtime_monitor_identity import routed_identity

    return routed_identity(runtime_home, require_async_retirement=require_async_retirement)


def start_application(*, health_timeout: float = _DEFAULT_HEALTH_TIMEOUT_S) -> int:
    """Publish a healthy new generation; the predecessor retires itself."""
    from zdd import diagnostics
    from . import status_monitor_runtime as smr
    from .runtime_identity import PROCESS_GENERATION

    if not smr._status_monitor_enabled():
        return 0
    environment = Path(sys.prefix).resolve()
    slot = environment.parent if environment.name == ".venv" else environment
    directory = routing_dir()
    guard = _acquire_cutover_lock(directory, timeout_s=health_timeout)
    child = None
    birth = None
    published = None
    installed = False
    try:
        table = routing.read_table(directory, strict=True) or {}
        raw = table.get("active")
        previous = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
        token = load_or_create_control_token()
        if previous is not None:
            try:
                current = ControlClient(previous.base_url, token=token).health()
                if (
                    current.get("status") == "ready" and current.get("published") is True
                    and current.get("pid") == previous.pid
                    and current.get("runtime_slot") == slot.name
                    and current.get("runtime_generation") == PROCESS_GENERATION
                    and previous.pid is not None
                    and previous.process_start_time is not None
                    and diagnostics.process_start_time(previous.pid) == previous.process_start_time
                    and routing.read_table(directory, strict=True) == table
                ):
                    return 0
            except (OSError, ValueError):
                pass
        port = pick_free_port()
        child = spawn_passive(sys.executable, port=port)
        birth = diagnostics.process_start_time(child.pid)
        if birth is None:
            raise RuntimeError("New monitor process identity is unavailable")
        client = ControlClient(f"http://{_BIND}:{port}", token=token)
        deadline = time.monotonic() + health_timeout
        while True:
            try:
                health = client.health()
                ready = (
                    health.get("status") == "ready" and health.get("pid") == child.pid
                    and health.get("runtime_slot") == slot.name
                    and health.get("runtime_generation") == PROCESS_GENERATION
                    and diagnostics.process_start_time(child.pid) == birth
                )
            except (OSError, ValueError):
                ready = False
            if ready:
                break
            if child.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("New application monitor did not become healthy")
            time.sleep(0.1)
        published, _ = routing.publish_active_with_previous_guarded(
            directory, bind=_BIND, port=port, pid=child.pid, version=slot.name,
            process_start_time=birth, demote_existing=True, expected_active=previous,
            lock_deadline=deadline,
        )
        promoted = client.promote()
        if not promoted.get("adopted"):
            detail = promoted.get("error")
            suffix = f": {detail}" if detail else ""
            raise RuntimeError(f"New application monitor refused publication{suffix}")
        health = client.health()
        if (
            health.get("status") != "ready" or health.get("published") is not True
            or health.get("pid") != child.pid or health.get("runtime_slot") != slot.name
            or health.get("runtime_generation") != PROCESS_GENERATION
            or diagnostics.process_start_time(child.pid) != birth
            or active_generation_for_pid(child.pid) != published.generation
        ):
            raise RuntimeError("Published application monitor health is unconfirmed")
        installed = True
        return 0
    finally:
        try:
            if not installed and child is not None:
                if published is not None and not routing.restore_previous_if_owner(
                    directory, pid=child.pid, generation=published.generation,
                ):
                    raise RuntimeError("New monitor publication changed; retained for owner recovery")
                if child.poll() is None and birth is not None:
                    cleanup = diagnostics.terminate_pid_if_identity(child.pid, birth, exit_timeout=10)
                    if cleanup.get("exit_confirmed") is not True:
                        raise RuntimeError("New monitor cleanup is unconfirmed")
        finally:
            guard.release()


def _health_check(host: str, port: int, *, require_async_retirement: bool = False) -> bool:
    from .status_monitor_health import check_successor

    return check_successor(host, port, ControlClient, require_async_retirement=require_async_retirement)


def _make_client(base_url: str) -> ControlClient:
    return ControlClient(base_url, config_dir=routing_dir(), timeout=65.0)


def _preparation_remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise CutoverError("status-monitor preparation deadline exceeded")
    return remaining


class _PreparationClient:
    def __init__(self, client: ControlClient, deadline: float) -> None:
        self.client = client
        self.deadline = deadline

    def health(self) -> dict[str, Any]:
        remaining = _preparation_remaining(self.deadline)
        return self.client._request("health", total_timeout=min(remaining, _PREPARATION_PROBE_TIMEOUT_S))


def _predecessor_health_check(host: str, port: int) -> bool:
    from .status_monitor_health import check_predecessor

    return check_predecessor(host, port, ControlClient)


def _is_status_monitor_cmdline(cmdline: str) -> bool:
    from .runtime_monitor_identity import is_monitor_commandline

    return is_monitor_commandline(cmdline)


def _iter_status_monitor_pids() -> set[int]:
    if os.name == "nt":
        from . import windows_process_census

        return {
            item["pid"] for item in windows_process_census.snapshot()
            if _is_status_monitor_cmdline(item["command_line"])
        }
    argv = ["ps", "-eo", "pid=,args="]
    out = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False)  # noqa: S603
    if out.returncode != 0:
        raise OSError(f"native monitor process census failed (exit {out.returncode})")
    hits: set[int] = set()
    for line in (out.stdout or "").splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        pid_s, cmdline = parts
        try:
            pid = int(pid_s)
        except ValueError:
            continue
        if _is_status_monitor_cmdline(cmdline):
            hits.add(pid)
    return hits


def _reap_abandoned_passive(record: dict[str, Any] | None) -> dict[str, Any]:
    from .runtime_monitor_abort import reap_legacy_passive

    return reap_legacy_passive(routing_dir(), record, census=_iter_status_monitor_pids)


def activate_after_update(
    *,
    runtime_python: str | None = None,
    health_timeout: float = _DEFAULT_HEALTH_TIMEOUT_S,
    drain_timeout: float = _DEFAULT_DRAIN_TIMEOUT_S,
    monitor_was_live: bool | None = None,
    cutover_guard: SingleInstance | None = None,
    spawned_handles: list[subprocess.Popen[Any]] | None = None,
    transition_custody: ExitStack | None = None,
    asynchronous_retirement: bool = False,
    retirement_predecessor: dict[str, Any] | None = None,
    retired_predecessor: tuple[int, str] | None = None,
) -> dict[str, Any]:
    """Installer seam: cut over a live monitor after activating a new slot."""
    from . import status_monitor_reap_stale
    from . import status_monitor_runtime as smr
    from . import runtime_monitor_retirements as retirements

    if spawned_handles is not None:
        print("Monitor transition: validating owning guard", flush=True)
    if cutover_guard is not None:
        if (
            not isinstance(cutover_guard, SingleInstance)
            or not cutover_guard.held
            or cutover_guard.lock_path.resolve() != (routing_dir() / "cutover.lock").resolve()
        ):
            raise ValueError("Installer cutover requires the held guard for this runtime root")

    summary: dict[str, Any] = {
        "enabled": smr._status_monitor_enabled(),
        "action": "noop",
    }
    if not summary["enabled"]:
        summary["reason"] = "disabled"
        return summary
    refusal = breadcrumb.recovery_refusal(
        routing_dir(), breadcrumb.read_breadcrumb(routing_dir()),
    )
    if refusal is not None and not asynchronous_retirement:
        summary.update(action="refused", reason=refusal, result={"ok": False, "error": refusal})
        return summary
    guarded = not asynchronous_retirement and guarded_recovery.enabled()
    restart_arguments: dict[str, Any] = {}
    if runtime_python is not None:
        restart_arguments["runtime_python"] = runtime_python
    if spawned_handles is not None:
        restart_arguments["spawned_handles"] = spawned_handles
    from .runtime_monitor_identity import activation_liveness

    if asynchronous_retirement:
        from . import runtime_monitor_replacement as replacement

        selected_predecessor = replacement.active(smr._aw_runtime_home())
        lock_live = bool(locks.read_lock(smr._monitor_lock_path()))
        monitor_was_live = bool(monitor_was_live or lock_live)
        if retired_predecessor is not None:
            lock_live, monitor_was_live = activation_liveness(
                monitor_was_live, retired_predecessor, asynchronous=True,
                guard=cutover_guard, handles=spawned_handles, predecessor=retirement_predecessor,
            )
        routed_live = replacement.active(smr._aw_runtime_home(), fallback=True) is not None or retirement_predecessor is not None
    else:
        lock_live, monitor_was_live = activation_liveness(
            monitor_was_live, retired_predecessor, asynchronous=False,
            guard=cutover_guard, handles=spawned_handles, predecessor=retirement_predecessor,
        )
    if not asynchronous_retirement and not lock_live:
        try:
            routed_live = (
                guarded_recovery.routed_owner_present(routing_dir()) if guarded
                else routed_monitor_identity() is not None
            )
        except (OSError, ValueError, ConnectionError):
            summary.update(
                action="refused", reason="routed-monitor-unverified",
                result={"ok": False, "error": "Routed monitor identity could not be verified"},
            )
            return summary
    elif not asynchronous_retirement:
        routed_live = False
    if not lock_live and not routed_live:
        if monitor_was_live and not asynchronous_retirement:
            summary["action"] = "restart"
            summary["restart"] = smr._restart_status_monitor(**restart_arguments)
            if cutover_guard is None or spawned_handles is None:
                status_monitor_reap_stale.schedule_delayed_daemon_health_reap()
            return summary
        if not monitor_was_live and retired_predecessor is None:
            summary["reason"] = "no-live-monitor"
            return summary
    active_url = (
        selected_predecessor.base_url if selected_predecessor is not None else None
    ) if asynchronous_retirement else _monitor_control_url_from_route()
    if active_url is None and guarded:
        try:
            active_url = guarded_recovery.active_endpoint(routing_dir()).base_url
        except (OSError, ValueError):
            pass
    if active_url is None and not asynchronous_retirement:
        if guarded:
            summary.update(
                action="refused", reason="guarded-recovery-no-control-listener",
                result={"ok": False, "error": "Live monitor has no verifiable control listener"},
            )
            return summary
        if monitor_was_live:
            summary["action"] = "restart"
            summary["restart"] = smr._restart_status_monitor(**restart_arguments)
            if cutover_guard is None or spawned_handles is None:
                status_monitor_reap_stale.schedule_delayed_daemon_health_reap()
            return summary
        summary["reason"] = "no-routed-monitor"
        return summary

    try:
        lease = cutover_guard if cutover_guard is not None else _acquire_cutover_lock(routing_dir())
    except AlreadyRunningError as exc:
        summary["reason"] = f"cutover-busy:{exc.holder_pid or 'unknown'}"
        return summary
    py = runtime_python or sys.executable
    make_client = _make_client
    health_check = _health_check
    predecessor_health_check = _predecessor_health_check
    options = {}
    transition_started = not guarded
    local_custody = ExitStack()
    if transition_custody is not None:
        def make_client(base_url: str) -> ControlClient:
            client = _make_client(base_url)
            client.transition_custody = transition_custody
            return client
    try:
        publication_guard = None
        if asynchronous_retirement:
            from zdd.cutover_lock import CutoverLockedError

            try:
                publication_guard, retirement_predecessor, options, outgoing_deferred = replacement.prepare(
                    smr._aw_runtime_home(), retirement_predecessor,
                    incumbent_expected=bool(lock_live or monitor_was_live or retirement_predecessor),
                    custody=local_custody, timeout=health_timeout + drain_timeout + 60.0,
                )
            except CutoverLockedError as error:
                summary.update(
                    action="refused", reason=str(error), result={"ok": False, "error": str(error)},
                )
                return summary
        else:
            prior = breadcrumb.read_breadcrumb(routing_dir())
            refusal = breadcrumb.recovery_refusal(routing_dir(), prior)
            if refusal is not None:
                summary.update(action="refused", reason=refusal, result={"ok": False, "error": refusal})
                return summary
        if guarded:
            predecessor = guarded_recovery.observe(routing_dir(), control_token_path())
            try:
                predecessor = guarded_recovery.negotiate(
                    routing_dir(), control_token_path(), ControlClient, timeout=_READ_TIMEOUT_S,
                    observed=predecessor,
                )
            except (OSError, ValueError) as exc:
                summary["predecessor_recovery"] = {
                    "available": False, "reason": type(exc).__name__,
                }

            def make_client(base_url: str) -> ControlClient:
                return ControlClient(
                    base_url, token=predecessor.token, config_dir=routing_dir(), timeout=65.0,
                    transition_custody=transition_custody or local_custody,
                    guarded_predecessor=predecessor,
                )

            published_successor: routing.Endpoint | None = None

            def guarded_health_check(host: str, port: int) -> bool:
                return guarded_recovery.successor_healthy(
                    host, port, make_client, expected=published_successor,
                )

            def guarded_activate_successor(endpoint: routing.Endpoint) -> None:
                nonlocal published_successor
                if (
                    endpoint.pid is None
                    or guarded_recovery.active_endpoint(routing_dir()) != endpoint
                    or locks.process_start_time(endpoint.pid) != endpoint.process_start_time
                ):
                    raise guarded_recovery.RecoveryUnavailable("successor-publication-changed")
                client = make_client(endpoint.base_url)
                health = client.health()
                if type(health.get("pid")) is not int or health["pid"] != endpoint.pid:
                    raise guarded_recovery.RecoveryUnavailable("successor-identity-changed")
                published_successor = endpoint
                promoted = client.promote()
                if not isinstance(promoted, dict) or promoted.get("adopted") is not True:
                    raise guarded_recovery.RecoveryUnavailable("successor-promotion-refused")
                if (
                    not guarded_health_check(endpoint.client_host, endpoint.port)
                    or guarded_recovery.active_endpoint(routing_dir()) != endpoint
                ):
                    raise guarded_recovery.RecoveryUnavailable("successor-serving-unconfirmed")
                from .runtime_monitor_demand import retain_transition_demand

                (transition_custody or local_custody).enter_context(
                    retain_transition_demand(routing_dir().parent, endpoint.pid),
                )

            health_check = cast(Any, guarded_health_check)
            predecessor_health_check = lambda host, port: predecessor.predecessor_healthy(host, port, make_client)
            options = {
                "expected_old": predecessor.route, "refuse_old": lambda current: None,
                "refuse_restoration": predecessor.refuse_restoration,
                "drain_before_publish": True, "on_published": guarded_activate_successor,
                "drain_predecessor": bool(predecessor.receiver.runtime_generation),
                "retire_failed_predecessor": lambda endpoint: guarded_recovery.retire_failed_predecessor(
                    routing_dir(), predecessor, published_successor,
                ),
            }
        transition_started = True
        reserved = asynchronous_retirement and retirements.reserve(
            smr._aw_runtime_home(), retirement_predecessor, committed=False,
        )
        retirement_complete = False
        if spawned_handles is not None:
            print("Monitor transition: checking prior recovery", flush=True)
        pre_recovery = breadcrumb.read_breadcrumb(routing_dir())
        summary["recovery"] = (
            {"deferred": True} if asynchronous_retirement else
            breadcrumb.recover_stale_cutover(routing_dir(), make_client, health_check=health_check)
        )
        if summary["recovery"].get("refused"):
            reason = breadcrumb.refusal_reason(summary["recovery"])
            summary.update(action="refused", reason=reason, result={"ok": False, "error": reason})
            return summary
        if spawned_handles is not None:
            print("Monitor transition: checking abandoned passive custody", flush=True)
        summary["passive_reap"] = (
            {"deferred": True} if asynchronous_retirement else _reap_abandoned_passive(pre_recovery)
        )
        if summary["passive_reap"].get("refused"):
            reason = breadcrumb.refusal_reason(summary["passive_reap"])
            summary.update(action="refused", reason=reason, result={"ok": False, "error": reason})
            return summary
        prepared_health = None
        successor_capabilities: set[str] = set()

        def preparation_client(base_url: str) -> _PreparationClient:
            return _PreparationClient(make_client(base_url), health_deadline)

        def spawn(port: int) -> Any:
            nonlocal prepared_health
            handle = spawn_passive(py, port=port)
            if spawned_handles is not None:
                spawned_handles.append(handle)
                print(f"Monitor transition: passive spawned pid={getattr(handle, 'pid', None)} port={port}", flush=True)
            if asynchronous_retirement:
                from .status_monitor_health import prepared_check

                check = prepared_check(
                    handle, routing_dir(), preparation_client if sys.platform == "linux" else make_client,
                    supported_capabilities=successor_capabilities,
                )

                def check_preparation(host: str, port: int) -> bool:
                    if sys.platform != "linux":
                        return check(host, port)
                    _preparation_remaining(health_deadline)
                    if handle.poll() == PREPARED_PORT_BUSY_EXIT:
                        raise CutoverError(_BUSY_SUCCESSOR_PORT)
                    ready = check(host, port)
                    _preparation_remaining(health_deadline)
                    return ready

                prepared_health = check_preparation
            return handle

        published_successor = None
        if asynchronous_retirement and options.get("retire_failed_predecessor") is not None:
            from .runtime_monitor_grace import retirement_callback
            options["retire_failed_predecessor"] = retirement_callback(options["retire_failed_predecessor"], successor_capabilities, lambda: published_successor)
        def activate_successor(endpoint: routing.Endpoint) -> None:
            nonlocal retirement_complete, published_successor
            if reserved and retirement_predecessor is not None:
                retirement_complete = not retirements.commit(
                    smr._aw_runtime_home(), retirement_predecessor,
                )
            published_successor = endpoint
            if make_client(endpoint.base_url).promote().get("adopted") is not True:
                raise ValueError("status-monitor successor refused promotion")

        def serving_successor(host: str, port: int) -> bool:
            return published_successor is not None and guarded_recovery.successor_healthy(
                host, port, make_client, expected=published_successor,
            )

        orch = CutoverOrchestrator(
            routing_dir(),
            bind=_BIND,
            version=None,
            spawn_passive=spawn,
            health_check=(lambda host, port: prepared_health is not None and prepared_health(host, port))
            if asynchronous_retirement else health_check,
            predecessor_health_check=predecessor_health_check,
            make_client=make_client,
            pick_free_port=pick_free_port,
            **options,
            self_retirement=asynchronous_retirement,
            activate_successor=activate_successor if asynchronous_retirement else None,
            serving_health_check=serving_successor if asynchronous_retirement else None,
        )
        if spawned_handles is not None:
            print("Monitor transition: entering native cutover", flush=True)
        run_kwargs: dict[str, Any] = {"held_lock": publication_guard} if asynchronous_retirement else {}
        health_deadline = time.monotonic() + health_timeout
        result = orch.run(
            health_timeout=health_timeout, drain_timeout=drain_timeout, force=False, **run_kwargs,
        )
        remaining = health_deadline - time.monotonic()
        if (
            asynchronous_retirement and remaining > 0 and result.error == _BUSY_SUCCESSOR_PORT
            and result.rolled_back and not result.committed and not result.publication_uncertain
        ):
            failed_port = result.new_port
            result = orch.run(
                health_timeout=remaining, drain_timeout=drain_timeout, force=False, **run_kwargs,
            )
            result.steps.insert(0, f"successor bind collision on port {failed_port}; retried after rollback")
        if reserved and retirement_predecessor is not None:
            if not result.committed and not result.publication_uncertain:
                retirements.cancel(smr._aw_runtime_home(), retirement_predecessor)
        if asynchronous_retirement:
            published = result.committed or result.publication_uncertain
            result.retirement_pending = bool(
                published and (outgoing_deferred or reserved and not retirement_complete)
            )
        summary["action"] = "cutover"
        summary["result"] = result.to_dict()
    finally:
        try:
            try:
                local_custody.close()
            finally:
                if cutover_guard is None:
                    lease.release()
        finally:
            # Only legacy transitions use the delayed backstop, including when
            # local cleanup or lease release raises. Owned asynchronous
            # retirement never adds a second cleanup owner.
            if transition_started and not asynchronous_retirement and (
                cutover_guard is None or spawned_handles is None
            ):
                status_monitor_reap_stale.schedule_delayed_daemon_health_reap()
    return summary


def installer_after_update() -> int:
    """Report the existing transition outcome without masking an incomplete update."""
    summary = activate_after_update(
        monitor_was_live=os.environ.get("AGENT_WORKTREES_MONITOR_WAS_LIVE") == "1",
    )
    action = str(summary.get("action") or "noop")
    if summary.get("enabled") is False:
        print("status-monitor disabled; skipped")
        return 0
    if action == "noop":
        print(f"status-monitor {summary.get('reason', 'noop')}; left as-is")
        return 0 if summary.get("reason") == "no-live-monitor" else 1
    if action == "restart":
        restart = summary.get("restart")
        if isinstance(restart, dict):
            if restart.get("already_current") is True:
                print("no routed live monitor; current monitor already owns the host")
                return 0
            if restart.get("spawned") is True:
                print("no routed live monitor; restarted the current monitor")
                return 0
        print("no routed live monitor; restart attempt did not spawn a monitor")
        return 1
    raw_result = summary.get("result")
    result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
    if action == "cutover" and result.get("ok") is True:
        print(f"cut over live monitor to port {result.get('new_port')}")
        return 0
    print(f"status-monitor transition incomplete ({result.get('error') or summary.get('reason')})")
    return 1


def _acquire_cutover_lock(
    lock_root: Path,
    *,
    timeout_s: float = _CUTOVER_LOCK_TIMEOUT_S,
    poll_s: float = 0.2,
) -> SingleInstance:
    lease = SingleInstance(lock_root, service="status-monitor-cutover", lock_name="cutover.lock")
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            lease.acquire()
            return lease
        except AlreadyRunningError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(poll_s)


def monitor_live_now() -> bool:
    return _monitor_lock_is_live()


def live_endpoint() -> routing.Endpoint | None:
    return routing.read_active_endpoint(routing_dir(), verify_listener=False)


def clear_route_if_owner(pid: int) -> bool:
    return bool(routing.clear_if_owner(routing_dir(), pid=pid))


def publish_route(port: int, *, pid: int, version: str | None) -> routing.Endpoint:
    return routing.publish_active(
        routing_dir(),
        bind=_BIND,
        port=port,
        pid=pid,
        version=version,
        demote_existing=True,
    )


def active_generation_for_pid(pid: int) -> int | None:
    table = routing.read_table(routing_dir())
    raw = table.get("active") if isinstance(table, dict) else None
    endpoint = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
    if endpoint is None or endpoint.pid != pid:
        return None
    return int(endpoint.generation)
