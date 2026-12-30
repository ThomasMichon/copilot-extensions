"""Send a prepared SSH worktree mux launch to the selected local Manager."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from collections.abc import Callable, Iterable
from uuid import uuid4

from agent_remote_driver import mux_creation, worktree_mux_request
from agent_remote_driver.mux_observation import worktree_launch_data_dir

from . import mux_status_link


def ssh_caller() -> bool:
    return sys.platform == "win32" and any(
        os.environ.get(name) for name in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
    )


def create(
    argv: list[str], *, binary: str, session: str, prepare: Callable[[], Iterable[str]],
) -> subprocess.CompletedProcess[str] | None:
    if not ssh_caller() or not mux_creation.is_psmux(binary):
        return mux_creation.run_or_join(argv, binary=binary, session=session, prepare=prepare)
    if mux_creation.has_session(binary, session):
        return None
    argv.extend(prepare())
    return _submit(argv, session)


def _submit(argv: list[str], session: str) -> subprocess.CompletedProcess[str] | None:
    try:
        payload = {"session": session, "argv": argv[1:], "data_dir": worktree_launch_data_dir()}
        worktree_mux_request.parse(payload)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    root, manifest, diagnostic = mux_status_link._mux_selection()
    if diagnostic:
        raise RuntimeError("The selected Manager cannot provide host-side mux creation")
    if not mux_status_link._endpoint_available(root):
        if manifest is None or manifest.binding_unavailable:
            raise RuntimeError("Host-side mux creation requires the selected Manager")
        current, diagnostic = mux_status_link._selected_manager(root)
        if diagnostic or current != manifest or mux_status_link._default_root() != root:
            raise RuntimeError("The selected Manager changed before mux creation")
        if not mux_status_link._ensure_selected_manager(manifest, root)["applied"]:
            raise RuntimeError("The selected Manager is not ready for host-side mux creation")
    endpoint = mux_status_link.active_loopback_endpoint(root)
    if endpoint is None:
        raise RuntimeError("No active Manager route for host-side mux creation")
    health = mux_status_link.request_at_endpoint(
        endpoint, "mux-cutover-health-v1", uuid4().hex, {}, request_deadline_s=3.0,
    )
    if health.get("active") is not True or health.get("windows_worktree_mux_create") != worktree_mux_request.KIND:
        raise RuntimeError("The active Manager does not support host-side mux creation")
    try:
        result = mux_status_link.request_at_endpoint(
            endpoint, worktree_mux_request.KIND, uuid4().hex, payload, request_deadline_s=35.0,
        )
    except (OSError, RuntimeError) as exc:
        raise mux_creation.CreationUncertain("No confirmed host-side mux creation result") from exc
    if result.get("contract") != worktree_mux_request.KIND:
        raise mux_creation.CreationUncertain("No confirmed host-side mux creation result")
    status = result.get("status")
    if status == "joined":
        return None
    if status == "created":
        pane = result.get("pane")
        if isinstance(pane, str):
            return subprocess.CompletedProcess(argv, 0, pane, "")
    if status == "rejected":
        if result.get("reason") == "psmux-data-scope-mismatch":
            raise RuntimeError("The SSH caller and target Manager use different PSMux registries")
        raise RuntimeError("Manager refused host-side mux creation before dispatch")
    raise mux_creation.CreationUncertain("Host-side mux creation is unconfirmed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--describe-contract", action="store_true")
    mode.add_argument("--create", action="store_true")
    args = parser.parse_args(argv)
    if args.describe_contract:
        print(json.dumps({
            "contract": mux_creation.CONTRACT, "version": 1,
            "operations": [worktree_mux_request.KIND],
            "python": str(Path(sys.executable).absolute()),
        }))
        return 0
    try:
        if not ssh_caller():
            raise ValueError("Expected a Windows SSH caller")
        binary, session, command = mux_creation._request(sys.stdin)
        result = create([binary, *command], binary=binary, session=session, prepare=list)
        status = "joined" if result is None else "created"
    except (mux_creation.CreationUncertain, subprocess.TimeoutExpired):
        status = "unknown"
    except (OSError, ValueError, RuntimeError):
        status = "rejected"
    print(json.dumps({"contract": mux_creation.CONTRACT, "version": 1, "status": status}))
    return 0 if status in {"created", "joined"} else 3


if __name__ == "__main__":
    sys.exit(main())
