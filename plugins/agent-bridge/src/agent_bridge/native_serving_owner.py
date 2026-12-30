"""Verify selected native serving ownership without preparing or retiring a worker."""

from __future__ import annotations

import os
import re
import sys
from http.client import HTTPException
from pathlib import Path, PurePosixPath

from zdd import breadcrumb, routing

from . import boot_enrollment
from .client import BridgeClient, BridgeClientError, BridgeConnectionError
from .client_read_budget import ReadDeadlineExpired, command_deadline, pinned_loopback
from .install_paths import systemd_unit_name
from .native_serving_listener import listener_inode
from .serving_reconcile import ServingReconcileError, ServingRuntime, existing_auth_token

_OWNER_FIELDS = (
    "Id", "ActiveState", "SubState", "MainPID", "ControlGroup", "InvocationID", "NeedDaemonReload",
)


def _process_cgroups(pid: int) -> set[str]:
    text = Path(f"/proc/{pid}/cgroup").read_text(encoding="ascii")
    groups = set()
    for line in text.splitlines():
        hierarchy, controllers, group = line.split(":", 2)
        if (hierarchy == "0" and not controllers) or "name=systemd" in controllers.split(","):
            groups.add(group)
    return groups


def _capture(serving: ServingRuntime) -> tuple[str, str, str]:
    if sys.platform != "linux":
        raise ServingReconcileError("native owner verification requires Linux user systemd")
    home = Path.home().resolve()
    root, launcher = boot_enrollment._selected_launcher(home)
    configured = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    if root != serving.root.resolve(strict=True) or configured.resolve() != home / ".config":
        raise ServingReconcileError("selected Bridge service definition is unavailable")
    unit = systemd_unit_name(root)
    directory = home / ".config/systemd/user"
    boot_enrollment._check_path(directory)
    path = directory / unit
    state = boot_enrollment._properties(unit, extra=_OWNER_FIELDS)
    if (
        state["Id"] != unit or state["UnitFileState"] != "enabled"
        or state["NeedDaemonReload"] != "no"
        or not boot_enrollment._loaded_owned_unit(
            state, path, root, boot_enrollment.render_unit(root, launcher),
        )
    ):
        raise ServingReconcileError("selected Bridge service definition changed or is not owned")
    pid = serving.process.pid
    group = state["ControlGroup"]
    group_path = PurePosixPath(group)
    invocation = state["InvocationID"]
    if (
        state["ActiveState"] != "active" or state["SubState"] != "running"
        or state["MainPID"] != str(pid)
        or not group_path.is_absolute() or group_path.name != unit
        or group != str(group_path) or ".." in group_path.parts
        or not re.fullmatch(r"[a-f0-9]{32}", invocation) or invocation == "0" * 32
        or _process_cgroups(pid) != {group}
    ):
        raise ServingReconcileError("serving worker is not the selected native service MainPID")
    return unit, group, invocation


def _assert_current(serving: ServingRuntime) -> None:
    if os.path.lexists(breadcrumb.breadcrumb_path(serving.root)):
        raise ServingReconcileError("native ownership observation overlaps a cutover")
    table = routing.read_table(serving.root, strict=True) or {}
    if refusal := serving.refuse(table.get("active")):
        raise ServingReconcileError(refusal)
    endpoint = routing.Endpoint.from_dict(serving.route)
    if endpoint is None or serving.native_listener != listener_inode(endpoint):
        raise ServingReconcileError("native TCP listener changed during verification")


def _verify_authenticated_access(serving: ServingRuntime, endpoint: routing.Endpoint) -> None:
    def get_status(token: str) -> object:
        client = BridgeClient(endpoint.base_url, token, timeout=2, connect_grace=0)
        return client._request("GET", "/api/v1/status", allow_retry=False)

    token = existing_auth_token(serving.root)
    with pinned_loopback(), command_deadline(3):
        try:
            get_status("")
        except BridgeClientError as error:
            if error.status != 401:
                raise
        else:
            raise ServingReconcileError("selected Bridge status did not enforce authentication")
        _assert_current(serving)
        response = get_status(token)
    if not isinstance(response, dict) or not isinstance(epoch := response.get("epoch"), str) or not epoch:
        raise ServingReconcileError("selected Bridge worker did not confirm authenticated status")


def verify_native_serving_owner(serving: ServingRuntime) -> dict[str, str | int]:
    """Prove unit membership and authenticated serving access, not handoff readiness."""
    try:
        _assert_current(serving)
        unit, group, invocation = _capture(serving)
        endpoint = routing.Endpoint.from_dict(serving.route)
        if endpoint is None:
            raise ServingReconcileError("native ownership requires an exact loopback endpoint")
        _verify_authenticated_access(serving, endpoint)
        if (unit, group, invocation) != _capture(serving):
            raise ServingReconcileError("selected native owner changed during verification")
        _assert_current(serving)
        return {"state": "verified", "unit": unit, "main_pid": serving.process.pid}
    except (
        OSError, ValueError, HTTPException, BridgeClientError, BridgeConnectionError,
        ReadDeadlineExpired,
    ):
        raise ServingReconcileError("selected Bridge native ownership evidence is unavailable") from None
