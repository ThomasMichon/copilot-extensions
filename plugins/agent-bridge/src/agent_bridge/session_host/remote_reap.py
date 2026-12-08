"""Bridge side of a far-side Session Host stop over SSH.

The Bridge never signals a far-side process: it runs the one-shot
``remote_stop`` command over SSH and trusts only the far side's verdict.
Not part of the Host bundle; nothing here runs on the far side.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from ssh_manager import SSHConfig

log = logging.getLogger("agent-bridge")


class _StaticSource:
    def __init__(self, cfg: SSHConfig) -> None:
        self._cfg = cfg

    def get_ssh_config(self) -> SSHConfig:
        return self._cfg

    def refresh(self) -> SSHConfig:
        return self._cfg


async def reap_far_side_host(rec: Any, endpoint: dict[str, Any]) -> bool:
    """Ask a recorded far-side Host to stop; whether its exit was confirmed."""
    from dataclasses import replace

    from ssh_manager import ConnectionManager

    from .endpoints import ssh_config_from_endpoint
    from .remote_stop import parse_stop_verdict, remote_stop_command
    from .ssh_destination import (
        CONTROL_OPTIONS,
        NO_FORWARDING_OPTIONS,
        SshDestinationError,
        SshEndpointError,
        checked_remote_path,
        forced_options,
        frozen_route,
    )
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
    cfg = ssh_config_from_endpoint(endpoint)
    if mesh:
        # The stop's control master runs the stop command only: no forwarding
        # the ssh profile adds (a RemoteForward) may open on it.
        try:
            cfg = replace(cfg, extra_options=forced_options(
                cfg.extra_options, NO_FORWARDING_OPTIONS, decided=CONTROL_OPTIONS,
            ))
        except SshDestinationError:
            log.warning(
                "Remote Session Host stop is unconfirmed for session %s "
                "(malformed mesh endpoint)", rec.session_id,
            )
            return False
        # Every ssh process of the stop (master, command, exit) runs one
        # vetted view of the profile: none evaluates it again, and a proxy
        # route is refused before any connection.
        try:
            cfg = await asyncio.to_thread(frozen_route, cfg)
        except SshDestinationError:
            log.warning(
                "Remote Session Host stop is unconfirmed for session %s "
                "(the mesh SSH route cannot be frozen)", rec.session_id,
            )
            return False
    host = cfg.host_alias
    mgr = None
    confirmed_dead = False
    try:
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
        # A mesh stop's own manager withholds every recorded value from its
        # logs, ssh launches and errors (ssh-manager's redaction policy).
        mgr = ConnectionManager(redact_diagnostics=mesh)
        await mgr.ensure_connected(host, _StaticSource(cfg), [])
        # The verdict must be the final line exactly as printed.
        result = await mgr.exec_command(host, command, timeout=20.0, raw_stdout=True)
        verdict = parse_stop_verdict(result.exit_code, result.stdout)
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
    finally:
        if mgr is not None:
            with contextlib.suppress(Exception):
                await mgr.disconnect(host)
    return confirmed_dead
