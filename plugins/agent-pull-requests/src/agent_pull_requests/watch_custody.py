"""Exact reserved-child handshakes, not shared active-owner discovery."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .watch_installation import WatchInstallation
from .watch_private import write_private
from .watch_runtime import WatchInstance, WatchRuntime

_REPARSE_POINT = 0x400


def require_absent(installation: WatchInstallation, *, create_lease: bool = True) -> None:
    """Probe native writer availability, not stale rendezvous or holder PID text."""
    from single_instance_lease import SingleInstance

    if os.path.lexists(installation.state_root):
        info = installation.state_root.stat(follow_symlinks=False)
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
        ):
            raise PermissionError("watch absence probe requires an ordinary state directory")
        from .watch_storage import read_transition_phase

        phase = read_transition_phase(installation.state_root)
        if phase == "active":
            from .watch_transition_active import active_lease_probe, preflight_watch_state

            preflight_watch_state(installation.state_root, installation=installation)
            probe = active_lease_probe(installation.state_root)
            if probe is not None:
                lease, identity = probe
                lease.acquire(expected_file_identity=identity)
                lease.release()
            return
        if phase != "absent":
            raise PermissionError(f"watch absence probe refuses transition phase ({phase})")
        if not create_lease and not os.path.lexists(
            installation.state_root / "agent-pull-requests-watch.lock"
        ):
            return
        lease = SingleInstance(installation.state_root, service="agent-pull-requests-watch")
        lease.acquire()
        lease.release()


def endpoint_value(endpoint: tuple[str, int, str]) -> dict[str, Any]:
    host, port, token = endpoint
    if (
        host != "127.0.0.1" or type(port) is not int or not 0 < port <= 65535
        or not isinstance(token, str) or not 32 <= len(token) <= 256
        or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for char in token)
    ):
        raise ValueError("watch custody requires a private authenticated loopback endpoint")
    return {"host": host, "port": port, "token": token}


def endpoint_tuple(value: object) -> tuple[str, int, str]:
    if not isinstance(value, dict) or set(value) != {"host", "port", "token"}:
        raise ValueError("watch endpoint custody has unknown or missing fields")
    endpoint = value["host"], value["port"], value["token"]
    endpoint_value(endpoint)
    return endpoint


def launch_path(installation: WatchInstallation, document: dict[str, Any]) -> Path:
    # The transaction ID has already been validated by the journal reader.
    return installation.run_root / f'watch-owner-launch-{document["transactionId"]}.json'


def publish_launch(
    installation: WatchInstallation, instance: WatchInstance, *,
    endpoint: tuple[str, int, str], read_health: Callable[[], dict[str, Any]],
    environment: Mapping[str, str] | None = None,
) -> None:
    """The actual effect-free child writes once under its live controller's guard."""
    from .watch_journal import (
        _cleanup_document, _controller_held, _passive_health, _read_identity,
    )

    installation.require_current(environment=environment)
    document = _read_identity(installation, environment=environment)
    _controller_held(installation, document["controller"], None)
    _cleanup_document(installation, document)
    if (
        instance.pid != os.getpid() or document["phase"] != "prepared"
        or document["successor"] is not None
        or document["launchInstanceId"] != instance.instance_id
        or document["target"] != instance.runtime.evidence()
        or (document["predecessor"] is not None
            and instance.pid == document["predecessor"]["pid"])
    ):
        raise PermissionError("watch launch is not the exact reserved passive child")
    value = endpoint_value(endpoint)
    health = instance.require_live(
        installation, read_health=read_health, environment=environment,
    )
    _passive_health(instance, health)
    # Recheck all custody after the live health proof, before publication.
    if _read_identity(installation, environment=environment) != document:
        raise PermissionError("watch launch transaction changed during attestation")
    _controller_held(installation, document["controller"], None)
    installation.require_current(environment=environment)
    _cleanup_document(installation, document)
    write_private(launch_path(installation, document), {
        "schema": 1, "transactionId": document["transactionId"],
        "installation": document["installation"], "instance": instance.evidence(),
        "endpoint": value,
    }, replace=False)


def read_launch(
    installation: WatchInstallation, document: dict[str, Any], *,
    environment: Mapping[str, str] | None = None,
) -> tuple[WatchInstance, tuple[str, int, str]]:
    """Read only the known transaction's receipt; health and control remain separate."""
    from .watch_journal import _json_object, _private_bytes

    raw = _private_bytes(launch_path(installation, document))
    if raw is None:
        raise FileNotFoundError("watch reserved child has not published launch custody")
    value = _json_object(raw)
    if (
        set(value) != {"schema", "transactionId", "installation", "instance", "endpoint"}
        or type(value["schema"]) is not int or value["schema"] != 1
        or value["transactionId"] != document["transactionId"]
        or value["installation"] != document["installation"]
    ):
        raise PermissionError("watch launch receipt belongs to another transaction or cell")
    target = WatchRuntime.from_identity_evidence(
        document["target"], installation, environment=environment,
    )
    recorded = value["instance"]
    if not isinstance(recorded, dict):
        raise ValueError("watch launch instance must be an object")
    pid = recorded.get("pid")
    start_time = recorded.get("startTime")
    instance_id = recorded.get("instanceId")
    if (
        type(pid) is not int
        or not isinstance(start_time, str)
        or not isinstance(instance_id, str)
    ):
        raise ValueError("watch launch instance fields are invalid")
    instance = WatchInstance(target, pid, start_time, instance_id)
    if (
        instance.evidence() != recorded or instance.instance_id != document["launchInstanceId"]
        or (document["predecessor"] is not None
            and instance.pid == document["predecessor"]["pid"])
        or document["successor"] not in (None, instance.evidence())
    ):
        raise PermissionError("watch launch receipt does not match its reserved child")
    endpoint = endpoint_tuple(value["endpoint"])
    if document["endpoints"]["successor"] not in (None, value["endpoint"]):
        raise PermissionError("watch launch endpoint changed after binding")
    return instance, endpoint
