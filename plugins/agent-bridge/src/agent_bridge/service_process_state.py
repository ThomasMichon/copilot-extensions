"""Daemon liveness and process-state helpers for ``agent-bridge`` CLI."""

from __future__ import annotations

import json
import os
import sys
from typing import Any


def _core() -> Any:
    from . import __main__ as core

    return core


def _active_endpoint() -> Any:
    """The daemon endpoint recorded in ``active.json``, or ``None``."""
    core = _core()
    try:
        from zdd.routing import read_active_endpoint

        return read_active_endpoint(core._INSTALL_DIR, verify_listener=False)
    except Exception:
        return None


def _active_route() -> dict[str, Any] | None:
    """The raw ``active`` entry of ``active.json``, or ``None``."""
    core = _core()
    from .routing_state import active_route

    return active_route(core._INSTALL_DIR)


def _active_endpoint_port() -> int | None:
    """The routed daemon port, or ``None`` when no route has been published."""
    endpoint = _active_endpoint()
    if endpoint is not None and endpoint.port:
        return int(endpoint.port)
    # A venue launcher's forwarded route may predate ``bind`` in its entry.
    # Classify and read the port from ONE snapshot: a concurrent replacement
    # between two reads must not yield a missing row or another row's port.
    from .routing_state import active_route_is_forward

    route = _active_route()
    if route is not None and active_route_is_forward(route):
        try:
            return int(route["port"])
        except (KeyError, TypeError, ValueError):
            return None
    return None


def _active_endpoint_is_forward() -> bool:
    """Whether ``active.json`` routes to a bridge this machine only forwards to.

    A venue launcher (CodeSpace, container, SSH) records the host bridge's
    forwarded port there, marked ``"forwarded": true`` (older launchers wrote
    just ``{"port": N}``); a daemon always publishes its own ``pid`` and
    ``generation``. A local daemon started over that route takes it over: the
    sessions here then report to it, and the host loses them.
    """
    from .routing_state import active_route_is_forward

    return active_route_is_forward(_active_route())


def _service_port() -> int:
    """Resolved bridge port: live routing table > config (0 for dynamic) > platform default."""
    live = _active_endpoint_port()
    return live if live else _configured_port()


def _configured_port() -> int:
    """The port a local daemon is configured to bind: config (preserving 0 for dynamic)
    > platform default (never the live routing table, which may name a forwarded port)."""
    from .models import default_port

    core = _core()
    cfg_path = os.path.join(core._INSTALL_DIR, "config.yaml")
    if os.path.exists(cfg_path):
        try:
            import yaml

            with open(cfg_path, encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
            raw = data.get("port")
            if raw is not None and not isinstance(raw, bool):
                parsed = int(raw)
                if parsed >= 0:
                    return parsed
        except Exception:
            pass
    return default_port()


def _service_is_running() -> bool:
    """Quiet health probe -- direct GET, no client error spam."""
    core = _core()
    port = core._service_port()
    if not port or port <= 0:
        return False
    return core._service_health_on_port(port) is not None


def _service_health_on_port(
    port: int, *, timeout: float = 2.0, host: str = "127.0.0.1",
    require_ready: bool = True,
) -> dict[str, Any] | None:
    """Return Bridge health; retain unready identity only for explicit cleanup."""
    if not port or port <= 0:
        return None
    import http.client
    import urllib.request

    from zdd.routing import format_authority
    from .client_read_budget import open_response

    url = f"http://{format_authority(host, port)}/health"
    try:
        with open_response(urllib.request.Request(url), timeout=timeout) as resp:
            if resp.status != 200:
                return None
            body = json.loads(resp.read().decode("utf-8"))
    except (
        OSError,
        ValueError,
        UnicodeError,
        http.client.HTTPException,
        urllib.error.URLError,
    ):
        return None
    if (
        not isinstance(body, dict)
        or body.get("service") != "agent-bridge"
        or (require_ready and (
            body.get("status") != "ok" or body.get("ready") is not True
        ))
    ):
        return None
    return body


def _listening_ports_for_pid(pid: int) -> list[int]:
    """Best-effort listener census for one daemon process."""
    import re
    import subprocess as sp

    if pid <= 0:
        return []
    if sys.platform == "win32":
        command = (
            "@(Get-NetTCPConnection -State Listen -OwningProcess "
            f"{pid} -ErrorAction SilentlyContinue).LocalPort | "
            "Sort-Object -Unique"
        )
        try:
            result = sp.run(
                ["powershell", "-NoProfile", "-Command", command],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, sp.TimeoutExpired):
            return []
        return sorted(
            {
                int(line.strip())
                for line in (result.stdout or "").splitlines()
                if line.strip().isdigit()
            }
        )

    try:
        result = sp.run(
            ["ss", "-lptnH"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, sp.TimeoutExpired):
        return []
    ports: set[int] = set()
    for line in (result.stdout or "").splitlines():
        if f"pid={pid}," not in line:
            continue
        match = re.search(r":(\d+)\s", line)
        if match:
            ports.add(int(match.group(1)))
    return sorted(ports)


def _undrain_service_at(port: int) -> bool:
    """Release one directly addressed daemon's drain gate."""
    from .client import (
        BridgeClient,
        BridgeClientError,
        BridgeConnectionError,
    )
    from .config import load_or_create_auth_token

    client = BridgeClient(
        f"http://127.0.0.1:{port}",
        load_or_create_auth_token(),
        timeout=10,
    )
    try:
        client.undrain()
    except (
        BridgeClientError,
        BridgeConnectionError,
        OSError,
        UnicodeError,
        ValueError,
    ):
        return False
    return True


def _matching_routed_version(pid: int, port: int) -> str | None:
    """Version from a route entry that names this exact daemon."""
    core = _core()
    from zdd.routing import Endpoint, read_table

    table = read_table(core._INSTALL_DIR) or {}
    for key in ("active", "previous"):
        raw = table.get(key)
        endpoint = Endpoint.from_dict(raw) if isinstance(raw, dict) else None
        if (
            endpoint is not None
            and endpoint.pid == pid
            and endpoint.port == port
        ):
            return endpoint.version
    return None


def _same_endpoint(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is right
    return (
        left.bind,
        left.port,
        left.pid,
        left.generation,
    ) == (
        right.bind,
        right.port,
        right.pid,
        right.generation,
    )


def _reconcile_live_dynamic_daemon() -> bool:
    """Adopt a healthy port-0 singleton stranded behind stale routing."""
    core = _core()
    stale = core._active_endpoint()
    pid = core._pid_from_lock(0)
    if not pid:
        return False
    candidate: tuple[int, dict[str, Any]] | None = None
    for port in core._listening_ports_for_pid(pid):
        health = core._service_health_on_port(port)
        if health is not None:
            candidate = (port, health)
            break
    if candidate is None:
        return False
    port, _health = candidate

    from zdd import routing

    with routing._routing_lock(core._INSTALL_DIR):
        table = routing.read_table(core._INSTALL_DIR) or {}
        active_raw = table.get("active")
        from .routing_state import active_route_is_forward

        if active_route_is_forward(active_raw):
            return False
        current = (
            routing.Endpoint.from_dict(active_raw)
            if isinstance(active_raw, dict)
            else None
        )
        if not core._same_endpoint(current, stale):
            return False
        if (
            current is not None
            and core._service_health_on_port(current.port, timeout=0.25)
            is not None
        ):
            return False
        health = core._service_health_on_port(port)
        if health is None:
            return False
        if health.get("draining") is True:
            if not core._undrain_service_at(port):
                return False
            health = core._service_health_on_port(port)
            if health is None or health.get("draining") is True:
                return False
        version = health.get("version") or core._matching_routed_version(pid, port)
        active, _previous = routing._publish_active_unlocked(
            core._INSTALL_DIR,
            bind=stale.bind if stale is not None else "127.0.0.1",
            port=port,
            pid=pid,
            version=version,
        )
    core._reconcile_service_marker(pid, active.version)
    return True


def _read_pid_file() -> int | None:
    core = _core()
    try:
        with open(core._PID_FILE, encoding="utf-8") as fh:
            return int((fh.read() or "").strip())
    except (OSError, ValueError):
        return None


def _service_pid() -> int | None:
    """Resolve the daemon PID from routing before stale service side files."""
    core = _core()
    endpoint = core._active_endpoint()
    if endpoint is not None and endpoint.pid:
        return int(endpoint.pid)
    if not core._active_endpoint_is_forward():
        # (A forwarded port's listener is the ssh session, not a bridge.)
        port = core._service_port()
        if port and port > 0:
            port_pid = core._pid_on_port(port)
            if port_pid:
                return int(port_pid)
    raw_pid = core._read_pid_file()
    return int(raw_pid) if raw_pid is not None else None


def _ensure_lock_is_fresh() -> bool:
    """Return True if another daemon-start attempt holds a fresh ensure lock."""
    import time

    core = _core()
    lock_path = getattr(core, "_ENSURE_LOCK", "")
    if not lock_path or not os.path.exists(lock_path):
        return False
    try:
        age = time.time() - os.path.getmtime(lock_path)
    except OSError:
        return False
    backoff = float(getattr(core, "_ENSURE_BACKOFF_S", 30.0))
    return 0.0 <= age < backoff


def _win_task_is_running(*, timeout: float = 3.0) -> bool:
    """Return True if the Windows Agent Bridge scheduled task State == 4 (Running)."""
    if sys.platform != "win32":
        return False
    import subprocess as sp

    core = _core()
    task_name = getattr(core, "_WIN_TASK_NAME", "Agent Bridge")
    script = (
        "$s = New-Object -ComObject Schedule.Service; $s.Connect(); "
        "[int]$s.GetFolder('\\').GetTask($env:AB_TASK_NAME).State"
    )
    try:
        from agent_procutil import no_window_kwargs

        res = sp.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "AB_TASK_NAME": str(task_name)},
            **no_window_kwargs(),
        )
    except Exception:
        return False
    return res.returncode == 0 and (res.stdout or "").strip() == "4"


def _service_process_is_live(*, probe_timeout: float = 1.0) -> bool:
    """Whether routing or service markers identify a live bridge process."""
    core = _core()
    endpoint = core._active_endpoint()
    candidates = {
        endpoint.pid if endpoint is not None else None,
        core._read_pid_file(),
        core._pid_from_lock(0),
    }
    candidates.discard(None)
    return any(
        core._pid_is_agent_bridge(int(pid), probe_timeout) for pid in candidates
    )


def _wait_for_service_start(
    *,
    timeout: float = 120,
    launch_grace: float = 15,
    platform_manager: str | None = None,
) -> bool:
    """Wait for liveness while a confirmed daemon process or launcher is still starting."""
    import time
    from .client_read_budget import remaining as budget_remaining

    core = _core()
    if platform_manager == "win_task":
        launch_grace = max(launch_grace, 45)
    left = budget_remaining()
    effective_timeout = min(float(timeout), left) if left is not None else float(timeout)
    if effective_timeout <= 0:
        return bool(core._service_is_running())
    launch_grace = max(0.1, min(float(launch_grace), effective_timeout))
    deadline = time.monotonic() + effective_timeout
    no_process_deadline = time.monotonic() + launch_grace
    saw_live_process = False
    while time.monotonic() < deadline:
        left = budget_remaining()
        if left is not None:
            deadline = min(deadline, time.monotonic() + left)
        if core._service_is_running():
            return True
        probe_timeout = max(
            0.05, min(1.0, deadline - time.monotonic())
        )
        live_process = core._service_process_is_live(
            probe_timeout=probe_timeout
        )
        launcher_active = not live_process and _ensure_lock_is_fresh()
        if live_process or launcher_active:
            saw_live_process = True
            no_process_deadline = min(deadline, time.monotonic() + launch_grace)
        elif saw_live_process:
            if time.monotonic() >= no_process_deadline:
                return False
        elif time.monotonic() >= no_process_deadline:
            return False
        rem = deadline - time.monotonic()
        if rem > 0:
            time.sleep(min(1.0, rem))
    budget_remaining()
    return bool(core._service_is_running())


_REAP_LOCK_TIMEOUT_S = 5.0


def _reap_stale_active_route(core: Any) -> bool:
    """Reap an advertised-but-dead active route before spawning a replacement.

    Serializes recovery with ``CutoverLock`` (bounded by the active command
    deadline), keeps HTTP probes/undrain calls outside the routing file lock,
    and revalidates the active route before undraining so a concurrently
    replaced retiring predecessor is never reopened.
    """
    import time
    from .client_read_budget import ReadDeadlineExpired, remaining
    from zdd.cutover_lock import CutoverLock, CutoverLockedError

    left = remaining()
    budget = min(_REAP_LOCK_TIMEOUT_S, left) if left is not None else _REAP_LOCK_TIMEOUT_S
    deadline = time.monotonic() + max(0.0, budget)
    poll = min(0.05, max(0.005, budget / 4.0)) if budget > 0 else 0.01
    cutover_lock = CutoverLock(core._INSTALL_DIR)
    try:
        cutover_lock.acquire(timeout=max(0.0, deadline - time.monotonic()), poll=poll)
    except CutoverLockedError:
        remaining()
        return False
    except ReadDeadlineExpired:
        raise
    except Exception:
        remaining()
        return False
    try:
        remaining()
        try:
            from pathlib import Path
            from zdd import routing
            from .config import load_config
            from .routing_state import repair_retirement_safe_route

            repair = repair_retirement_safe_route(
                Path(core._INSTALL_DIR), Path(load_config().db_path).expanduser(), deadline=deadline,
            )
        except ReadDeadlineExpired:
            raise
        except Exception:
            remaining()
            return False
        remaining()
        owner = repair.promoted
        if owner is None:
            return False
        promoted = owner.port
        active_before = routing.read_active_endpoint(core._INSTALL_DIR, verify_listener=False)
        if active_before != owner:
            return False
        health = core._service_health_on_port(promoted)
        remaining()
        if health is None:
            return False
        if health.get("draining") is True:
            active_now = routing.read_active_endpoint(core._INSTALL_DIR, verify_listener=False)
            if active_now != owner:
                return False
            if not core._undrain_service_at(promoted):
                return False
            remaining()
            health = core._service_health_on_port(promoted)
            remaining()
            if health is None or health.get("draining") is True:
                return False
        return bool(core._service_is_running())
    finally:
        cutover_lock.release()
