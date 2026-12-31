"""Optional Bridge turn observations for exact Worktrees JSON identities."""

from __future__ import annotations

import http.client
import io
import json
import math
import os
import re
import stat
import subprocess
import time
import urllib.parse
from argparse import Namespace
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from agent_procutil.owned_budget import OwnedExecutionBudget
from agent_procutil.owned_process import OwnedCleanupError, run_caller_owned
from worktree_identity import WorktreeMachineIdentityError, execution_machine_from_fields

Identity = tuple[str, str, str, str]
_STATES = frozenset({"busy", "idle", "input_required", "autopilot_stopped", "error"})
_SOURCES = frozenset({"registration", "managed", "mux"})
_UTC_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|\+00:00)")
_UNKNOWN = dict.fromkeys(
    ("turn_state", "last_activity_at", "liveness", "registered_at", "updated_at",
     "undelivered_inbox_depth", "turn_state_source"),
)


def identity(project: object, machine: object, worktree: object, native: object) -> Identity | None:
    if (
        isinstance(project, str) and project.strip()
        and isinstance(machine, str) and machine.strip()
        and isinstance(worktree, str) and worktree.strip()
        and isinstance(native, str) and native.strip()
    ):
        return project, machine.casefold(), worktree, native
    return None


def owner_identity(
    row: dict[str, Any], project: object, worktree: object, native: object,
) -> Identity | None:
    machine_context = row.get("machine_context")
    if isinstance(machine_context, dict) and machine_context.get("status") == "unavailable":
        return None
    try:
        machine = execution_machine_from_fields(row)
    except WorktreeMachineIdentityError:
        return None
    return identity(project, machine, worktree, native)


def _reporting_machine(context: object) -> str | None:
    from . import worktrees_reporting
    from .worktrees_projection_index import ProjectionError

    if isinstance(context, dict):
        try:
            worktrees_reporting.validate(context)
        except ProjectionError:
            return None
        machine = context.get("execution_machine")
        if context["status"] == "resolved" and isinstance(machine, str):
            return machine
    return None


def _worktree_identity(
    row: dict[str, Any], project: str | None,
    reported_machines: dict[str, str | None] | None = None,
) -> Identity | None:
    repo = row.get("repo")
    if project is not None and repo is not None and repo != project:
        return None
    native = row.get("head_session_id")
    if "reciprocal_relation" in row:
        from .list_inventory import annotate_row

        native = annotate_row(dict(row))["head_session_id"]
    owner = project if project is not None else repo
    machine_row = row
    if reported_machines and isinstance(owner, str) and owner in reported_machines:
        machine_row = {"machine": reported_machines[owner], "machine_context": row.get("machine_context")}
    return owner_identity(machine_row, owner, row.get("id"), native)


def _utc_stamp(value: object) -> str | None:
    if not isinstance(value, str) or not _UTC_STAMP.fullmatch(value):
        return None
    try:
        stamp = datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        return None
    return value if stamp.utcoffset() == timedelta(0) else None


def _epoch_seconds(value: object) -> int | float | None:
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    return None


def _turn_fields(row: dict[str, Any]) -> dict[str, object] | None:
    source = row.get("turn_state_source")
    state = row.get("turn_state")
    depth = row.get("undelivered_inbox_depth")
    known_depth = depth if type(depth) is int and 0 <= depth < 2**63 else None
    if source == "registry":
        liveness = row.get("liveness")
        return {
            "turn_state": state if state in ("running", "idle") else None,
            "last_activity_at": _epoch_seconds(row.get("last_activity_at")),
            "liveness": liveness if isinstance(liveness, str) and liveness.strip() else None,
            "registered_at": _epoch_seconds(row.get("registered_at")),
            "updated_at": _epoch_seconds(row.get("updated_at")),
            "undelivered_inbox_depth": known_depth,
            "turn_state_source": source,
        }
    if not isinstance(source, str) or source not in _SOURCES:
        return None
    known = isinstance(state, str) and state in _STATES
    return {
        **_UNKNOWN,
        "turn_state": state if known else None,
        "last_activity_at": _utc_stamp(row.get("last_activity_at")),
        "undelivered_inbox_depth": known_depth,
        "turn_state_source": source if known else None,
    }


def _index(report: object, *, fleet: bool) -> dict[Identity, dict[str, object] | None]:
    if not isinstance(report, dict) or type(report.get("version")) is not int or report["version"] != 1:
        return {}
    rows = report.get("bridges")
    sources = report.get("sources")
    if not isinstance(rows, list) or not isinstance(sources, dict):
        return {}
    hosts = sources.get("hosts")
    result: dict[Identity, dict[str, object] | None] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = identity(row.get("project"), row.get("machine"), row.get("worktree_id"), row.get("session_id"))
        if key is None:
            continue
        route = row.get("route")
        host = route.get("host") if isinstance(route, dict) else None
        evidence = hosts.get(host) if isinstance(hosts, dict) and isinstance(host, str) else None
        if (
            key in result or row.get("control_reason") == "identity_ambiguous"
            or (fleet and not (isinstance(evidence, dict) and evidence.get("availability") == "available"))
        ):
            result[key] = None
        else:
            result[key] = _turn_fields(row)
    return result


def _selected_bridge(budget: OwnedExecutionBudget) -> tuple[list[str], dict[str, str]]:
    from . import _peer_launch, peer_launch_adapter, reconcile

    if "COPILOT_EXTENSIONS_CONTEXT" in os.environ:
        reference = peer_launch_adapter.context_reference()
        if reference is None:
            raise ValueError("Bridge observation requires a valid installation context")
        owner_root, context = reference
        peer, environment, python = _peer_launch._resolve_peer(
            "agent-worktrees", owner_root, context, "agent-bridge", allow_native=False,
        )
        if python is None:
            raise ValueError("Bridge has no completed runtime")
        root = Path(peer["pluginRoot"])
        runtime_id = _peer_launch.retained_runtime_identity(root, python, "agent_bridge")
        prefix = _peer_launch.retained_runtime_prefix(
            root, python, "agent_bridge", runtime_identity=runtime_id,
        )
    else:
        payload = reconcile.core_installed_payload_dir("agent-bridge")
        if payload is None:
            raise ValueError("Bridge payload is unavailable")
        installation = reconcile.resolve_runtime_installation("agent-bridge", payload, budget=budget)
        if (
            installation.status != "ready" or installation.context is not None
            or installation.actual_mode not in {"legacy", "application"}
        ):
            raise ValueError("Bridge observation requires the selected installation's native context")
        root = installation.runtime_root
        python = _peer_launch._peer_python_inprocess({
            "pluginId": "agent-bridge", "pluginRoot": str(root),
            "versionsRoot": str(root / "versions"), "payloadRoot": str(payload),
        })
        if python is None:
            raise ValueError("Bridge has no completed runtime")
        prefix = [str(python), "-I", "-B", "-X", "utf8", "-m", "agent_bridge"]
        environment = _peer_launch.legacy_peer_environment(dict(os.environ))
        if not any(
            environment.get(var)
            for var in ("AGENT_BRIDGE_CONFIG_DIR", "AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_HOME")
        ):
            environment["AGENT_BRIDGE_INSTALL_DIR"] = str(root)
    environment["AGENT_BRIDGE_NO_ENSURE"] = "1"
    return prefix, environment


_AUTH_TOKEN_LINE = re.compile(r"^\s*token\s*:\s*(\S+)", re.MULTILINE)
_LOOPBACK_BINDS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_HTTP_REPORT_BYTES = 8 * 1024 * 1024
_ROW_STR_KEYS = ("machine", "project", "worktree_id", "session_id", "directory", "namespace")


def _regular_non_symlink(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(info.st_mode)
        and not stat.S_ISLNK(info.st_mode)
        and not (getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    )


def _loopback_bridge_endpoint(environment: Mapping[str, str]) -> tuple[str, int, str] | None:
    """Resolve the validated Bridge installation's exact loopback bind, port, and token."""
    from zdd import routing
    from zdd.routing import Endpoint

    raw_dir = (
        environment.get("AGENT_BRIDGE_CONFIG_DIR")
        or environment.get("AGENT_BRIDGE_INSTALL_DIR")
        or environment.get("AGENT_BRIDGE_HOME")
    )
    if not isinstance(raw_dir, str) or not raw_dir.strip():
        return None
    config_dir = Path(raw_dir.strip()).expanduser()
    active_path = config_dir / "active.json"
    auth_path = config_dir / "auth.yaml"
    if not (_regular_non_symlink(active_path) and _regular_non_symlink(auth_path)):
        return None
    try:
        table = routing.read_table(config_dir)
        raw_active = table.get("active") if isinstance(table, dict) else None
        if not isinstance(raw_active, dict):
            return None
        ep = Endpoint.from_dict(raw_active)
        if ep is None:
            return None
        bind = ep.bind.strip().lower()
        if bind not in _LOOPBACK_BINDS:
            return None
        extra_host = raw_active.get("host")
        if isinstance(extra_host, str) and extra_host.strip() and extra_host.strip().lower() not in _LOOPBACK_BINDS:
            return None
        if type(ep.port) is not int or not 1 <= ep.port <= 65535:
            return None
        match = _AUTH_TOKEN_LINE.search(auth_path.read_text(encoding="utf-8"))
        if not match:
            return None
        token = match.group(1).strip().strip("\"'")
        if not token or any(ch in token for ch in ("\r", "\n", "\x00")):
            return None
        return bind, ep.port, token
    except (OSError, ValueError, TypeError):
        return None


def _is_valid_bridge_report(value: object, *, fleet: bool) -> bool:
    """Match ``agent_bridge.bridge_fleet_inventory.validate_report`` strictly."""
    if not (
        isinstance(value, dict)
        and type(value.get("version")) is int
        and value["version"] == 1
        and isinstance(value.get("bridges"), list)
        and isinstance(value.get("sources"), dict)
        and type(value.get("complete")) is bool
    ):
        return False
    if fleet and not isinstance(value["sources"].get("hosts"), dict):
        return False
    return all(
        isinstance(row, dict)
        and isinstance(row.get("handle"), str)
        and bool(row["handle"])
        and isinstance(row.get("status"), str)
        and isinstance(row.get("control"), str)
        and (row.get("route") is None or isinstance(row["route"], dict))
        and (row.get("live") is None or type(row["live"]) is bool)
        and (row.get("active") is None or type(row["active"]) is bool)
        and all(row.get(key) is None or isinstance(row[key], str) for key in _ROW_STR_KEYS)
        for row in value["bridges"]
    )


class _DeadlineSocketIO(io.RawIOBase):
    """Enforce a total wall-clock deadline across every underlying socket recv."""

    def __init__(self, sock: Any, *, deadline: float) -> None:
        super().__init__()
        self._sock = sock
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("bridge loopback HTTP deadline exceeded")
        self._sock.settimeout(rem)
        n = int(self._sock.recv_into(b))
        if time.monotonic() > self._deadline:
            raise TimeoutError("bridge loopback HTTP deadline exceeded")
        return n


def _make_deadline_response_class(deadline: float) -> type[http.client.HTTPResponse]:
    class _DeadlineHTTPResponse(http.client.HTTPResponse):
        def __init__(
            self, sock: Any, debuglevel: int = 0, method: str | None = None, url: str | None = None,
        ) -> None:
            super().__init__(sock, debuglevel=debuglevel, method=method, url=url)
            self._orig_fp: Any = self.fp
            self.fp = io.BufferedReader(_DeadlineSocketIO(sock, deadline=deadline))

        def close(self) -> None:
            try:
                super().close()
            finally:
                if self._orig_fp is not None:
                    try:
                        self._orig_fp.close()
                    except Exception:
                        pass
                    self._orig_fp = None

    return _DeadlineHTTPResponse


def _http_get_json(
    conn: http.client.HTTPConnection,
    path: str,
    *,
    headers: dict[str, str],
    deadline: float,
    max_bytes: int,
) -> tuple[int, object]:
    rem = deadline - time.monotonic()
    if rem <= 0:
        return 0, None
    conn.timeout = rem
    if conn.sock is not None:
        conn.sock.settimeout(rem)
    conn.request("GET", path, headers=headers)
    rem = deadline - time.monotonic()
    if rem <= 0:
        return 0, None
    if conn.sock is not None:
        conn.sock.settimeout(rem)
    resp = conn.getresponse()
    try:
        status = resp.status
        chunks: list[bytes] = []
        total = 0
        while True:
            if time.monotonic() > deadline:
                return 0, None
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return status, None
            chunks.append(chunk)
        if status != 200 or time.monotonic() > deadline:
            return status, None
        return status, json.loads(b"".join(chunks).decode("utf-8"))
    finally:
        resp.close()


_DIRECT_HTTP_PROTOCOL_FLOOR = 44  # PLUGIN_READINESS_PROTOCOL_VERSION
_DIRECT_HTTP_PROTOCOL_MAX = 53  # HTTP_PROTOCOL_VERSION


def _health_supports_fast_path(health: object, *, fleet: bool) -> bool:
    if not isinstance(health, dict) or health.get("service") != "agent-bridge":
        return False
    version = health.get("protocol_version")
    if type(version) is not int or version < _DIRECT_HTTP_PROTOCOL_FLOOR:
        return False
    raw_min = health.get("min_protocol_version")
    if raw_min is None:
        peer_min = 0
    elif type(raw_min) is int and 0 <= raw_min <= version:
        peer_min = raw_min
    else:
        return False
    if peer_min > _DIRECT_HTTP_PROTOCOL_MAX:
        return False
    caps = health.get("capabilities")
    if not isinstance(caps, dict):
        return False
    inv = caps.get("bridge_inventory")
    if type(inv) is not int or inv < 2:
        return False
    if not fleet:
        return True
    if health.get("mode") == "hub":
        return True
    if not (caps.get("bridge_fleet") == 1 and caps.get("bridge_fleet_transport") == 1):
        return False
    fed = health.get("federation")
    if not isinstance(fed, dict) or fed.get("connected") is not True:
        return False
    refl = fed.get("fleet_bridge_reflection")
    return isinstance(refl, dict) and refl.get("state") == "ready"


def _observe_loopback_http(
    environment: Mapping[str, str],
    project: str | None,
    *,
    fleet: bool,
    budget_end: float,
) -> object:
    """Fast-path read directly from the local Bridge daemon's ``/api/v1/bridges`` API.

    Avoids spawning a Python subprocess and directly consumes the daemon's warm
    Hub-to-Spoke fleet reflection mirror when available. For ``fleet=True``,
    gates on ``/health`` capability negotiation and requests
    ``transport=federation`` so unenrolled spokes fail fast without starting
    duplicate SSH discovery. Enforces a capped absolute wall-clock deadline
    across headers and streaming body reads, preserving CLI fallback budget.
    """
    now = time.monotonic()
    remaining = budget_end - now
    if remaining < 0.6:
        return None
    resolved = _loopback_bridge_endpoint(environment)
    if resolved is None:
        return None
    bind, port, token = resolved
    http_deadline = now + min(3.0 if fleet else 1.5, remaining * 0.4)
    scheme = "Bear" + "er "
    headers = {"Authorization": scheme + token, "Accept": "application/json"}
    conn = http.client.HTTPConnection(bind, port, timeout=max(0.05, http_deadline - time.monotonic()))
    conn.response_class = _make_deadline_response_class(http_deadline)
    try:
        health_status, health = _http_get_json(
            conn, "/health", headers=headers, deadline=http_deadline, max_bytes=256 * 1024,
        )
        if health_status != 200 or not _health_supports_fast_path(health, fleet=fleet):
            return None
        params: dict[str, str] = {}
        if project is not None:
            params["project"] = project
        else:
            params["all_projects"] = "true"
        if fleet:
            params["fleet"] = "true"
            if isinstance(health, dict) and health.get("mode") != "hub":
                params["transport"] = "federation"
        path = f"/api/v1/bridges?{urllib.parse.urlencode(params)}"
        status, parsed = _http_get_json(
            conn, path, headers=headers, deadline=http_deadline, max_bytes=_MAX_HTTP_REPORT_BYTES,
        )
        if status != 200 or not _is_valid_bridge_report(parsed, fleet=fleet):
            return None
        if fleet and isinstance(parsed, dict):
            feed = parsed.get("federation_feed")
            if isinstance(feed, dict) and feed.get("state") != "ready":
                return None
        return parsed
    except (OSError, TimeoutError, ValueError, TypeError, http.client.HTTPException):
        return None
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _observe(project: str | None, *, fleet: bool, deadline: float | None) -> object:
    now = time.monotonic()
    end = now + (20.0 if fleet else 3.0)
    if deadline is not None:
        end = min(end, deadline)
    if end - now <= 0.1:
        return None
    budget = OwnedExecutionBudget(end, min(1.0, (end - now) / 4))
    try:
        prefix, environment = _selected_bridge(budget)
        direct = _observe_loopback_http(
            environment, project, fleet=fleet, budget_end=end,
        )
        if direct is not None:
            return direct
        args = [*prefix, *([] if project is None else ["--project", project]), "list", "--json"]
        if fleet:
            args.append("--fleet")
        elif project is None:
            args.append("--all-projects")
        response = run_caller_owned(
            args, timeout=None, budget=budget, env=environment,
            max_stdout_bytes=8 * 1024 * 1024, max_stderr_bytes=64 * 1024,
        )
        return json.loads(response.stdout) if response.returncode == 0 else None
    except OwnedCleanupError:
        raise
    except (ImportError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def annotate(
    entries: list[tuple[dict[str, Any], Identity | None]], *,
    observe: bool = True, project: str | None = None, fleet: bool = False,
    deadline: float | None = None, preserve_legacy_shape: bool = False,
) -> None:
    keys = {key for _, key in entries if key is not None}
    if project is None:
        projects = {key[0] for key in keys}
        if len(projects) == 1:
            project = next(iter(projects))
    evidence = _index(_observe(project, fleet=fleet, deadline=deadline), fleet=fleet) if observe and keys else {}
    if preserve_legacy_shape and not any(evidence.get(key) is not None for key in keys):
        return
    for row, key in entries:
        row.update((evidence.get(key) if key is not None else None) or _UNKNOWN)


def annotate_list(
    rows: list[dict[str, Any]], args: Namespace, *, current: bool = True,
    deadline: float | None = None, project: str | None = None,
    advisory_projects: set[str] | None = None,
    reporting_contexts: dict[str, object] | None = None,
) -> None:
    # Older Bridge owners read Worktrees with these modes during inventory discovery.
    if any(
        getattr(args, flag, False)
        for flag in ("passive", "cache_only", "mux_details", "stream", "follow")
    ):
        return
    reported_machines = {
        owner: _reporting_machine(context)
        for owner, context in (reporting_contexts or {}).items() if context is not None
    }
    annotate(
        [
            (row, _worktree_identity(row, project, reported_machines) if current and (
                not advisory_projects or str(row.get("repo")) not in advisory_projects
            ) else None)
            for row in rows
        ],
        observe=current, project=project, deadline=deadline, preserve_legacy_shape=True,
    )


def annotate_fleet(hosts: list[dict[str, Any]], project: str, timeout: float) -> None:
    from .delegate_cli import host_roster_is_current

    entries = [
        (row, _worktree_identity(row, project) if current else None)
        for host in hosts
        for current in (host_roster_is_current(host),)
        for row in host["worktrees"]
    ]
    # The Bridge's own per-host timeout gets time to return partial evidence.
    annotate(entries, project=project, fleet=True, deadline=time.monotonic() + timeout + 3.0)
    for host in hosts:
        if not host_roster_is_current(host):
            for row in host["worktrees"]:
                row.update(_UNKNOWN)
