"""Read the resident Manager mux owner's actual serving generation."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import secrets
import stat
import time
from pathlib import Path
from typing import Any, Literal

from zdd import breadcrumb, diagnostics, publication_history, routing

from . import mux_daemon, mux_daemon_cutover, mux_daemon_process

SCHEMA = "worktree-manager.mux-serving-observation"
VERSION = 1
CUSTODY_VERSION = 1


class ServingObservationError(RuntimeError):
    """The Manager serving state cannot be established."""


def _existing_token(root: Path) -> tuple[str, tuple[int, int, int, int]]:
    path = mux_daemon_cutover.control_token_path(root)
    before = path.lstat()
    if (
        not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
        or getattr(before, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        or not 0 < before.st_size <= 4096
    ):
        raise ServingObservationError("existing Manager control credential is unavailable")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        content = stream.read(4097)
        after = os.fstat(stream.fileno())
    named = path.lstat()
    if (
        len(content) > 4096 or not os.path.samestat(before, opened)
        or not os.path.samestat(opened, after) or not os.path.samestat(opened, named)
        or opened.st_size != after.st_size or opened.st_mtime_ns != after.st_mtime_ns
        or opened.st_size != named.st_size or opened.st_mtime_ns != named.st_mtime_ns
    ):
        raise ServingObservationError("Manager control credential changed during observation")
    token = content.decode("utf-8").strip()
    if not token:
        raise ServingObservationError("existing Manager control credential is unavailable")
    return token, (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns)


def _live_owner(endpoint: routing.Endpoint) -> bool:
    from agent_procutil._daemon_instance_identity import birth_identity

    if endpoint.pid is None:
        return False
    try:
        birth_identity(endpoint.pid)
    except (OSError, RuntimeError, ValueError):
        return False
    return diagnostics.process_start_time(endpoint.pid) == endpoint.process_start_time


def _matches_health_owner(health: dict[str, Any], root: Path, endpoint: routing.Endpoint, token: str) -> bool:
    if "pid" in health or "process_start_time" in health:
        return (
            type(health.get("pid")) is int and health["pid"] == endpoint.pid
            and health.get("process_start_time") == endpoint.process_start_time
        )
    record = mux_daemon.read_lock_data(mux_daemon.lock_path(root))
    if not isinstance(record, dict):
        return False
    credential = record.get("manager_mux_token")
    return (
        type(record.get("pid")) is int and record["pid"] == endpoint.pid
        and record.get("start_time") == endpoint.process_start_time
        and record.get("manager_mux_endpoint") == routing.format_authority(endpoint.bind, endpoint.port)
        and isinstance(credential, str) and secrets.compare_digest(credential, token)
    )


def _routed_owner(table: dict[str, Any]) -> routing.Endpoint:
    raw = table.get("active")
    if not isinstance(raw, dict):
        raise ServingObservationError("routed Manager ownership is unconfirmed")
    endpoint = routing.Endpoint.from_dict(raw)
    if (
        endpoint is None or endpoint.bind != "127.0.0.1"
        or type(raw.get("port")) is not int or not 0 < endpoint.port < 65536
        or type(raw.get("pid")) is not int or endpoint.pid is None or endpoint.pid <= 0
        or type(raw.get("generation")) is not int or endpoint.generation <= 0
        or not isinstance(endpoint.version, str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,255}", endpoint.version) is None
        or endpoint.version.endswith(".")
        or not endpoint.process_start_time
        or not _live_owner(endpoint)
    ):
        raise ServingObservationError("routed Manager ownership is unconfirmed")
    return endpoint


_Health = Literal["ready", "unresponsive", "uncertain"]


def _bound_health(root: Path, table: dict[str, Any], endpoint: routing.Endpoint, timeout: float) -> _Health:
    from work_coalescing_singleton.client import DaemonUnavailable

    token, token_identity = _existing_token(root)
    client = mux_daemon_cutover.ControlClient(
        endpoint.base_url, root=root, timeout=min(timeout, 2.0), token=token,
        completion_timeout_s=min(timeout, 2.0),
    )
    health = None
    try:
        health = client.health()
    except (TimeoutError, ConnectionRefusedError):
        state: _Health = "unresponsive"
    except DaemonUnavailable as error:
        state = "unresponsive" if isinstance(error.__cause__, (TimeoutError, ConnectionRefusedError)) else "uncertain"
    else:
        state = "ready" if (
            isinstance(health, dict) and health.get("status") == "ready" and health.get("active") is True
            and health.get("runtime_generation") == endpoint.version
            and _matches_health_owner(health, root, endpoint, token)
        ) else "uncertain"
    if (
        routing.read_table(mux_daemon_cutover.routing_dir(root), strict=True) != table
        or not _live_owner(endpoint) or _existing_token(root) != (token, token_identity)
        or state == "ready" and (health is None or not _matches_health_owner(health, root, endpoint, token))
    ):
        return "uncertain"
    return state


def probe_publication_health(root: Path, table: dict[str, Any]) -> _Health:
    """Inspect an exact routed owner under cutover custody, not the breadcrumb's disposition."""
    try:
        return _bound_health(root, table, _routed_owner(table), 2.0)
    except (OSError, RuntimeError, TypeError, ValueError):
        return "uncertain"


def _closed_route_is_absent(root: Path, directory: Path, table: dict[str, Any], deadline: float) -> bool:
    """Observe recorded owners only; the caller must supply native fencing."""
    from zdd.process_exit import observe_original_exit

    if (
        set(table) != {"previous", "epoch", publication_history.KEY}
        or not isinstance(table["epoch"], str) or not table["epoch"]
    ):
        return False
    previous = table["previous"]
    history = publication_history.read(table)
    if (
        not isinstance(previous, dict)
        or set(previous) != {"bind", "port", "pid", "version", "generation", "process_start_time"}
        or not isinstance(previous["version"], str)
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,255}", previous["version"]) is None
        or previous["version"].endswith(".")
        or history is None or set(history) != {"version", "epoch", "saturated", "entries"}
        or history["saturated"] or not history["entries"]
    ):
        return False
    previous_identity = publication_history._endpoint(previous)
    if previous_identity is None or previous_identity not in history["entries"]:
        return False
    path = routing.routing_table_path(directory)
    before = path.lstat()
    if (
        not stat.S_ISREG(before.st_mode) or stat.S_ISLNK(before.st_mode)
        or getattr(before, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        or os.path.lexists(mux_daemon.lock_path(root))
        or os.path.lexists(breadcrumb.breadcrumb_path(directory))
    ):
        return False
    for entry in history["entries"]:
        if (
            time.monotonic() >= deadline or entry["bind"] != "127.0.0.1"
            or type(entry["pid"]) is not int or entry["pid"] <= 0
            or not isinstance(entry["process_start_time"], str) or not entry["process_start_time"]
            or entry["generation"] <= 0
        ):
            return False
        try:
            if observe_original_exit(entry["pid"], entry["process_start_time"]) is not True:
                return False
        except (OSError, ValueError, NotImplementedError):
            return False
    after = path.lstat()
    return (
        time.monotonic() < deadline and os.path.samestat(before, after)
        and before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns
        and routing.read_table(directory, strict=True) == table
        and not os.path.lexists(mux_daemon.lock_path(root))
        and not os.path.lexists(breadcrumb.breadcrumb_path(directory))
        and time.monotonic() < deadline
    )


def observe(root: Path, *, timeout: float = 2.0, ignore_custody_files: bool = False) -> dict[str, Any]:
    """Observe only; never start a daemon, create credentials, or change routing."""
    try:
        if (
            type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0
            or type(ignore_custody_files) is not bool
        ):
            raise ServingObservationError("Manager observation timeout is invalid")
        root = Path(root).resolve(strict=True)
        if not root.is_dir():
            raise ServingObservationError("Manager root is unavailable")
        directory = mux_daemon_cutover.routing_dir(root)
        if os.path.lexists(breadcrumb.breadcrumb_path(directory)):
            raise ServingObservationError("Manager cutover remains unsettled")
        table = routing.read_table(directory, strict=True)
        raw = table.get("active") if table is not None else None
        if raw is None:
            if (
                ignore_custody_files and table is not None
                and _closed_route_is_absent(root, directory, table, time.monotonic() + timeout)
            ):
                return {"state": "unfenced-absence", "generation": None}
            if (
                table is not None
                or os.path.lexists(routing.routing_table_path(directory))
                or os.path.lexists(mux_daemon.lock_path(root))
                or os.path.lexists(breadcrumb.breadcrumb_path(directory))
                or (not ignore_custody_files and (
                    os.path.lexists(directory / routing._LOCK_FILENAME)
                    or os.path.lexists(mux_daemon_cutover._cutover_lock_path(root))
                    or os.path.lexists(mux_daemon_process.spawn_lock_path(root))
                ))
            ):
                raise ServingObservationError("unrouted Manager ownership is unconfirmed")
            return {"state": "unfenced-absence" if ignore_custody_files else "inactive", "generation": None}
        assert table is not None
        endpoint = _routed_owner(table)
        if (
            _bound_health(root, table, endpoint, timeout) != "ready"
            or os.path.lexists(breadcrumb.breadcrumb_path(directory))
        ):
            raise ServingObservationError("routed Manager readiness is unconfirmed")
        return {"state": "ready", "generation": endpoint.version}
    except ServingObservationError:
        raise
    except Exception:  # noqa: BLE001 -- never expose owner diagnostics
        raise ServingObservationError("Manager serving state is unavailable") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--root", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--lock-paths", action="store_true")
    modes.add_argument("--unfenced-absence", action="store_true")
    parser.add_argument("--timeout", type=float, default=2.0)
    args = parser.parse_args(argv)
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 600:
        parser.error("--timeout must be between 0 and 600 seconds")
    try:
        if args.lock_paths:
            from .runtime_identity import running_generation

            root = args.root.resolve(strict=True)
            if not root.is_dir():
                raise ServingObservationError("Manager root is unavailable")
            directory = mux_daemon_cutover.routing_dir(root)
            result = {
                "schema": "worktree-manager.mux-serving-locks", "version": VERSION, "ok": True,
                "runtime_generation": running_generation(),
                "cutover": str(mux_daemon_cutover._cutover_lock_path(root)),
                "routing": str(directory / routing._LOCK_FILENAME),
                "spawn": str(mux_daemon_process.spawn_lock_path(root)),
            }
        else:
            result = {
                "schema": SCHEMA, "version": VERSION, "ok": True,
                **observe(args.root, timeout=args.timeout, ignore_custody_files=args.unfenced_absence),
            }
    except (OSError, RuntimeError, TypeError, ValueError):
        result = {"schema": SCHEMA, "version": VERSION, "ok": False, "state": "unknown"}
    print(json.dumps(result), flush=True)
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
