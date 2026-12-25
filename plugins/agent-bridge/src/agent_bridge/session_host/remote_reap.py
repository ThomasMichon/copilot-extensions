"""Bridge side of a far-side Session Host stop over SSH.

The Bridge never signals a far-side process: it runs the one-shot
``remote_stop`` command over a fresh, non-multiplexed SSH connection and
trusts only the far side's verdict. Not part of the Host bundle; nothing
here runs on the far side.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from typing import Any

from ssh_manager import build_remote_exec_args
from ssh_manager.manager_redaction import terminate_to_completion
from ssh_manager.process import terminate_ssh_process_tree
from ssh_manager.proxy import create_ssh_subprocess, redaction_kwargs

log = logging.getLogger("agent-bridge")

_STOP_TIMEOUT = 20.0


async def reap_far_side_host(rec: Any, endpoint: dict[str, Any]) -> bool:
    """Ask a recorded far-side Host to stop; whether its exit was confirmed."""
    from .endpoints import enrich_endpoint_ssh_config, ssh_config_from_endpoint
    from .remote_stop import parse_stop_verdict, remote_stop_command
    from .ssh_destination import SshEndpointError, checked_remote_path
    from .ssh_endpoint import checked_mesh_endpoint, is_mesh_ssh

    nonce = str(getattr(rec, "nonce", "") or "")
    state_file = str(getattr(rec, "state_file", "") or "")
    try:
        checked_remote_path(state_file)
    except ValueError:
        state_file = ""
    if not nonce or not state_file:
        # Nothing names this launch's Host, so nothing can ask it to stop:
        # only confirm that its recorded processes and session are gone.
        nonce = state_file = ""
    boundary = getattr(rec, "boundary", None)
    mesh = is_mesh_ssh(boundary, endpoint)
    if mesh:
        # An unvalidated mesh endpoint could name another machine: an
        # unusable one, or markers that disagree, leaves the stop
        # unconfirmed before any ssh runs.
        try:
            endpoint = checked_mesh_endpoint(boundary, endpoint)
        except SshEndpointError:
            log.warning(
                "Remote Session Host stop is unconfirmed for session %s "
                "(malformed mesh endpoint)", rec.session_id,
            )
            return False
    confirmed_dead = False
    try:
        cfg = await enrich_endpoint_ssh_config(
            ssh_config_from_endpoint(endpoint), endpoint, require_verified_access=True,
        )
        # The far side asks this launch's own Host (authority session, nonce,
        # boot id and start time verified first) to terminate its tree, then
        # confirms the Host, its child and every member of its session are
        # gone. Anything it cannot prove is unconfirmed: this returns False
        # and every awaiting caller keeps its record and ownership.
        command = remote_stop_command(
            state_file,
            str(rec.session_id),
            nonce,
            pids=(int(rec.host_pid), int(rec.child_pid)),
            wait_seconds=10.0,
        )
        # One-shot, non-multiplexed exec: overlapping stops for Hosts that
        # share an endpoint SSH config never contend on a ControlMaster socket
        # or issue ``-O exit`` against each other. A mesh stop withholds every
        # recorded value via ssh-manager's redaction policy.
        argv = build_remote_exec_args(cfg, command, connect_timeout=_STOP_TIMEOUT)
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await create_ssh_subprocess(
                *argv,
                config=cfg,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                **redaction_kwargs(mesh),
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=_STOP_TIMEOUT)
        except BaseException:
            if proc is not None:
                await terminate_to_completion(
                    functools.partial(terminate_ssh_process_tree, proc),
                    redact=mesh,
                )
            raise
        stdout = (out or b"").decode(errors="replace").rstrip()
        verdict = parse_stop_verdict(proc.returncode, stdout)
        confirmed_dead = verdict.gone
        if confirmed_dead:
            log.info("Remote Session Host stopped for session %s (%s)",
                     rec.session_id, verdict.reason)
        else:
            log.warning(
                "Remote Session Host stop is unconfirmed for session %s (%s)",
                rec.session_id, verdict.reason,
            )
    except Exception as exc:
        log.warning(
            "Remote Session Host stop failed for session %s (%s)",
            rec.session_id, type(exc).__name__,
        )
    return confirmed_dead
