"""Pluggable peer transport adapters and SSH-mesh stream builders for the fleet mirror."""

from __future__ import annotations

import json
import shlex
import subprocess
import threading
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from agent_procutil import no_window_kwargs
from machine_transport import MachineEntry

from .fleet_mirror import (
    FleetMirrorError,
    validate_origin_env_id,
    validate_project,
)

MAX_LINE_BYTES = 256 * 1024
MAX_SSH_ALIAS_BYTES = 128
DEFAULT_SERVER_ALIVE_INTERVAL = 15
DEFAULT_SERVER_ALIVE_COUNT_MAX = 3


def validate_ssh_alias(value: object) -> str:
    """Validate an SSH host alias against option injection and invalid characters."""
    if (
        not isinstance(value, str)
        or not value
        or len(value.encode("utf-8")) > MAX_SSH_ALIAS_BYTES
        or value.startswith("-")
        or any(ch.isspace() or ord(ch) < 32 for ch in value)
    ):
        raise FleetMirrorError("invalid ssh_alias")
    return value


@dataclass(frozen=True)
class PeerSpec:
    """One remote peer execution environment subscribed by the local monitor."""

    origin_env_id: str
    project: str
    ssh_alias: str
    platform: str = "linux"
    remote_command: tuple[str, ...] = ()
    forward_port: int | None = None

    def __post_init__(self) -> None:
        validate_origin_env_id(self.origin_env_id)
        validate_project(self.project)
        validate_ssh_alias(self.ssh_alias)
        if self.forward_port is not None and (
            type(self.forward_port) is not int or not 1 <= self.forward_port <= 65535
        ):
            raise FleetMirrorError("invalid forward_port")


class PeerTransportError(RuntimeError):
    """Raised when a peer transport fails to connect or loses its stream."""


class FleetTransportAdapter(Protocol):
    """Pluggable transport contract shared by SSH-mesh and future Gateway-hub adapters."""

    def open_stream(
        self,
        peer: PeerSpec,
        *,
        after_generation: str | None,
        after_revision: int | None,
        stop_event: threading.Event,
    ) -> Iterator[dict[str, Any]]:
        """Yield validated JSON-object feed frames until EOF, error, or ``stop_event``."""
        ...


def peers_from_machines(
    machines: Mapping[str, MachineEntry],
    *,
    local_machine: str,
    local_env: str,
    project: str,
    require_ready: bool = True,
) -> list[PeerSpec]:
    """Derive remote ``PeerSpec`` entries from a ``load_machines_yaml`` mapping."""
    clean_project = validate_project(project)
    local_machine_norm = local_machine.strip().lower()
    local_env_norm = local_env.strip().lower()
    result: list[PeerSpec] = []
    seen: set[tuple[str, str]] = set()
    for key in sorted(machines):
        entry = machines[key]
        if not entry.copilot:
            continue
        if require_ready and not entry.ssh_ready:
            continue
        machine_key = entry.key.strip().lower()
        for env in entry.ssh_environments:
            env_name = env.name.strip().lower()
            if not env.alias or not env_name:
                continue
            if machine_key == local_machine_norm and env_name == local_env_norm:
                continue
            origin_env_id = f"{machine_key}:{env_name}"
            dedup = (origin_env_id, clean_project)
            if dedup in seen:
                continue
            seen.add(dedup)
            result.append(
                PeerSpec(
                    origin_env_id=origin_env_id,
                    project=clean_project,
                    ssh_alias=env.alias,
                    platform="windows" if env_name == "windows" else "linux",
                )
            )
    return result


def build_remote_follow_command(peer: PeerSpec) -> str:
    """Build the remote current-roster follow CLI command run over SSH."""
    if peer.remote_command:
        return " ".join(shlex.quote(part) for part in peer.remote_command)
    parts = [
        peer.project,
        "list",
        "--json",
        "--current",
        "--stream",
        "--follow",
        "--cache-only",
        "--classify",
        "--mux-details",
    ]
    return " ".join(shlex.quote(part) for part in parts)


def build_ssh_follow_argv(
    peer: PeerSpec,
    *,
    ssh_binary: str = "ssh",
    server_alive_interval: int = DEFAULT_SERVER_ALIVE_INTERVAL,
    server_alive_count_max: int = DEFAULT_SERVER_ALIVE_COUNT_MAX,
) -> list[str]:
    """Build a non-interactive, keepalive-monitored SSH argv for streaming a peer feed."""
    return [
        ssh_binary,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ServerAliveInterval={int(server_alive_interval)}",
        "-o",
        f"ServerAliveCountMax={int(server_alive_count_max)}",
        "-T",
        "--",
        peer.ssh_alias,
        build_remote_follow_command(peer),
    ]


def build_ssh_port_forward_argv(
    peer: PeerSpec,
    *,
    local_port: int,
    remote_port: int,
    ssh_binary: str = "ssh",
    server_alive_interval: int = DEFAULT_SERVER_ALIVE_INTERVAL,
    server_alive_count_max: int = DEFAULT_SERVER_ALIVE_COUNT_MAX,
) -> list[str]:
    """Build a persistent headless ``ssh -N -L`` local port-forward tunnel argv."""
    if type(local_port) is not int or not 1 <= local_port <= 65535:
        raise FleetMirrorError("invalid local_port")
    if type(remote_port) is not int or not 1 <= remote_port <= 65535:
        raise FleetMirrorError("invalid remote_port")
    return [
        ssh_binary,
        "-N",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        f"ServerAliveInterval={int(server_alive_interval)}",
        "-o",
        f"ServerAliveCountMax={int(server_alive_count_max)}",
        "-L",
        f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
        "--",
        peer.ssh_alias,
    ]


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        return
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except OSError:
            pass


class SshFollowTransportAdapter:
    """Restart-resilient SSH transport streaming remote ``list --current --stream --follow``."""

    def __init__(
        self,
        *,
        ssh_binary: str = "ssh",
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
        server_alive_interval: int = DEFAULT_SERVER_ALIVE_INTERVAL,
        server_alive_count_max: int = DEFAULT_SERVER_ALIVE_COUNT_MAX,
    ) -> None:
        self._ssh_binary = ssh_binary
        self._popen = popen
        self._server_alive_interval = server_alive_interval
        self._server_alive_count_max = server_alive_count_max

    def open_stream(
        self,
        peer: PeerSpec,
        *,
        after_generation: str | None,
        after_revision: int | None,
        stop_event: threading.Event,
    ) -> Iterator[dict[str, Any]]:
        _ = (after_generation, after_revision)
        argv = build_ssh_follow_argv(
            peer,
            ssh_binary=self._ssh_binary,
            server_alive_interval=self._server_alive_interval,
            server_alive_count_max=self._server_alive_count_max,
        )
        try:
            proc = self._popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **no_window_kwargs(),
            )
        except OSError as exc:
            raise PeerTransportError(f"failed to spawn ssh for {peer.origin_env_id}: {exc}") from exc

        done = threading.Event()

        def _watch_stop() -> None:
            while not done.is_set():
                if stop_event.wait(timeout=0.1):
                    _terminate_process(proc)
                    return

        watcher = threading.Thread(
            target=_watch_stop,
            name=f"fleet-ssh-stop-{peer.origin_env_id}",
            daemon=True,
        )
        watcher.start()
        try:
            stdout = proc.stdout
            if stdout is None:
                raise PeerTransportError("ssh process stdout unavailable")
            while not stop_event.is_set():
                raw = stdout.readline(MAX_LINE_BYTES + 1)
                if not raw:
                    break
                if len(raw) > MAX_LINE_BYTES or not raw.endswith(b"\n"):
                    raise PeerTransportError("peer feed frame exceeded byte bound or truncated")
                try:
                    frame = json.loads(raw.decode("utf-8"))
                except (UnicodeError, ValueError) as exc:
                    raise PeerTransportError(f"invalid JSON frame from {peer.origin_env_id}") from exc
                if not isinstance(frame, dict):
                    raise PeerTransportError(f"non-object frame from {peer.origin_env_id}")
                yield frame
            if not stop_event.is_set():
                rc = proc.wait(timeout=2.0)
                stderr_text = ""
                if proc.stderr is not None:
                    try:
                        stderr_text = proc.stderr.read(512).decode("utf-8", errors="replace").strip()
                    except OSError:
                        stderr_text = ""
                if rc != 0:
                    detail = f": {stderr_text}" if stderr_text else ""
                    raise PeerTransportError(f"ssh exited with status {rc}{detail}")
        finally:
            done.set()
            _terminate_process(proc)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
            watcher.join(timeout=1.0)
