"""Concrete Copilot Driver ``VenueTransport`` adapters for local and remote venues.

Both ``DriverRemoteVenueTransport`` (Container, CodeSpace, Mesh SSH) and
``LocalDriverVenueTransport`` (local loopback) speak the standalone Copilot
Driver v2 registration and launch contract (``--prepare-launch``,
``--list-registrations``, ``--launch-v2``, and ``far_side_client.terminate``)
without duplicating custody or positive-proof state machines.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shlex
import signal
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_procutil import no_window_flags
from remote_login_shell import wrap_login_shell

from agent_bridge.session_host import far_side_client, far_side_v2

from .transports import (
    DirectTunnel,
    HostRegistration,
    TransportUnavailableError,
    TunnelHandle,
    VenueCapabilities,
    registration_from_driver_hint,
    select_registration,
)

log = logging.getLogger("agent-bridge.core-v2.driver-transport")

BundleBuilder = Callable[[], tuple[Path, str]]
ForwardFactory = Callable[[Any, int], Any]
SecretLookup = Callable[[str, str], str | None]

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SCRUBBED_LOCAL_ENV = frozenset({
    "AGENT_BRIDGE_ORIGINAL_ACQUISITION",
    "AGENT_BRIDGE_STARTUP_CONTEXT",
    "AGENT_BRIDGE_LAUNCH_ID",
})
_LAUNCH_REFUSAL_CODES = frozenset({
    "bad-arguments",
    "bad-secret",
    "bad-session",
    "bad-claim",
    "bad-registration",
    "bad-launch",
    "policy-refused",
    "unsupported-filesystem",
    "unsafe-directory",
    "no-subreaper",
    "instance-mismatch",
    "fenced",
})
_DEFAULT_REMOTE_DIR = "/tmp/agent-bridge"  # noqa: S108 -- remote POSIX cache path
_SSH_REMOTE_DIR_SUFFIX = ".cache/agent-bridge/session-host"


def _default_bundle_builder() -> tuple[Path, str]:
    from agent_remote_driver.session_host.bundle import build_session_host_bundle

    return build_session_host_bundle()


def _validate_env_overrides(env: Mapping[str, str] | None) -> list[tuple[str, str]]:
    if not env:
        return []
    pairs: list[tuple[str, str]] = []
    for key, value in env.items():
        if not isinstance(key, str) or not _ENV_NAME_RE.fullmatch(key):
            raise ValueError(f"invalid environment variable name: {key!r}")
        if not isinstance(value, str):
            raise ValueError(f"environment variable value for {key!r} must be a string")
        pairs.append((key, value))
    return pairs


def _prefix_posix_env(command: str, env: Mapping[str, str] | None) -> str:
    pairs = _validate_env_overrides(env)
    if not pairs:
        return command
    prefix = " ".join(f"{key}={shlex.quote(value)}" for key, value in pairs)
    return f"{prefix} {command}"


def _read_local_boot_id() -> str | None:
    if sys.platform != "linux":
        return None
    try:
        text = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None
    return text or None


def _read_proc_start_ticks(pid: int) -> int | None:
    """Return Linux ``/proc/<pid>/stat`` field 22 (start ticks), or ``None`` if absent."""
    if sys.platform != "linux" or pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_bytes()
    except OSError:
        return None
    if b")" not in raw:
        return None
    fields = raw.rpartition(b")")[2].split()
    if len(fields) < 20:
        return None
    try:
        return int(fields[19].decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        return None


async def _terminate_via_protocol(
    connect_host: str,
    connect_port: int,
    reg: HostRegistration,
    secret_hex: str,
    *,
    timeout: float,
) -> bool:
    if reg.host_start_ticks is None or reg.boot_id is None:
        return False
    auth = far_side_v2.make_auth(secret_hex, reg.session_id, reg.launch_id)
    expected = far_side_v2.expected_identity(
        port=reg.remote_port,
        host_pid=reg.host_pid,
        host_start_ticks=reg.host_start_ticks,
        boot_id=reg.boot_id,
    )
    status, remaining = await far_side_client.terminate(
        connect_host,
        connect_port,
        auth,
        expected,
        timeout=timeout,
    )
    return status == "complete" and remaining == 0


async def _stop_local_pid_verified(
    reg: HostRegistration,
    *,
    wait_s: float = 5.0,
    boot_id_reader: Callable[[], str | None] = _read_local_boot_id,
    ticks_reader: Callable[[int], int | None] = _read_proc_start_ticks,
    kill_fn: Callable[[int, int], None] = os.kill,
) -> bool:
    """Verify boot_id and process start_ticks before issuing ``SIGTERM`` locally."""
    if ticks_reader is _read_proc_start_ticks and sys.platform != "linux":
        return False
    current_boot = boot_id_reader()
    if current_boot is not None and reg.boot_id is not None and current_boot != reg.boot_id:
        return True
    actual_ticks = ticks_reader(reg.host_pid)
    if actual_ticks is None:
        return True
    if reg.host_start_ticks is None:
        return False
    if actual_ticks != reg.host_start_ticks:
        return True
    try:
        kill_fn(reg.host_pid, int(signal.SIGTERM))
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    except OSError:
        return False

    deadline = time.monotonic() + max(0.0, wait_s)
    while True:
        current = ticks_reader(reg.host_pid)
        if current is None or current != reg.host_start_ticks:
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)


@dataclass
class ForwardTunnel:
    """``TunnelHandle`` wrapper around an ``ssh_manager.LocalForward`` instance."""

    _forward: Any = field(repr=False)
    local_host: str
    local_port: int
    _closed: bool = field(default=False, init=False, repr=False)

    async def close(self) -> None:
        if self._closed:
            return
        await self._forward.cancel()
        self._closed = True


class DriverRemoteVenueTransport:
    """``VenueTransport`` over CodeSpace, Container, or Mesh SSH transports."""

    def __init__(
        self,
        transport: Any,
        *,
        venue_id: str,
        child_argv: Sequence[str],
        cwd: str | None = None,
        policy_context: str | None = None,
        remote_dir: str | None = None,
        capabilities: VenueCapabilities | None = None,
        bundle_builder: BundleBuilder | None = None,
        forward_factory: ForwardFactory | None = None,
        secret_lookup: SecretLookup | None = None,
        prepare_timeout_s: float = 30.0,
        list_timeout_s: float = 30.0,
        launch_timeout_s: float = 90.0,
        terminate_timeout_s: float = far_side_client.TERMINATE_TIMEOUT_S,
    ) -> None:
        if not child_argv or not all(isinstance(arg, str) and arg for arg in child_argv):
            raise ValueError("child_argv must be a non-empty sequence of non-empty strings")
        self._transport = transport
        self._venue_id = venue_id
        self._boundary = str(getattr(transport, "boundary", "remote") or "remote")
        self._child_argv = tuple(child_argv)
        self._cwd = cwd
        self._policy_context = policy_context
        self._remote_dir = remote_dir.rstrip("/") if remote_dir else None
        if capabilities is not None:
            self._capabilities = capabilities
        else:
            has_awake_probe = callable(getattr(transport, "is_running", None))
            no_wake = self._boundary in {"codespace", "container"} or has_awake_probe
            self._capabilities = VenueCapabilities(
                allow_passive_probe=True,
                allow_wake_on_reconcile=not no_wake,
            )
        self._bundle_builder = bundle_builder or _default_bundle_builder
        self._forward_factory = forward_factory
        self._secret_lookup = secret_lookup
        self._prepare_timeout_s = prepare_timeout_s
        self._list_timeout_s = list_timeout_s
        self._launch_timeout_s = launch_timeout_s
        self._terminate_timeout_s = terminate_timeout_s
        self._bundle_lock = asyncio.Lock()
        self._remote_bundle_path: str | None = None
        self._secrets: dict[tuple[str, str], str] = {}

    @property
    def venue_id(self) -> str:
        return self._venue_id

    @property
    def capabilities(self) -> VenueCapabilities:
        return self._capabilities

    def register_secret(self, session_id: str, launch_id: str, secret_hex: str) -> None:
        """Register a launch secret so ``stop_host`` can authenticate after a restart."""
        self._secrets[(session_id, launch_id)] = secret_hex

    def _lookup_secret(self, session_id: str, launch_id: str) -> str | None:
        if self._secret_lookup is not None:
            found = self._secret_lookup(session_id, launch_id)
            if found:
                return found
        return self._secrets.get((session_id, launch_id))

    async def _resolve_remote_dir(self) -> str:
        if self._remote_dir is not None:
            return self._remote_dir
        if self._boundary == "ssh":
            home_fn = getattr(self._transport, "home_dir", None)
            if callable(home_fn):
                try:
                    home = str(await home_fn()).rstrip("/")
                except Exception as exc:
                    raise TransportUnavailableError(
                        f"remote home resolution failed ({type(exc).__name__})"
                    ) from exc
                if home.startswith("/"):
                    self._remote_dir = f"{home}/{_SSH_REMOTE_DIR_SUFFIX}"
                    return self._remote_dir
        self._remote_dir = _DEFAULT_REMOTE_DIR
        return self._remote_dir

    async def _ensure_bundle(self) -> str:
        async with self._bundle_lock:
            if self._remote_bundle_path is not None:
                return self._remote_bundle_path
            try:
                local_path, _sha = await asyncio.to_thread(self._bundle_builder)
            except Exception as exc:
                raise TransportUnavailableError(
                    f"driver bundle build failed ({type(exc).__name__})"
                ) from exc
            remote_dir = await self._resolve_remote_dir()
            remote_bundle = f"{remote_dir}/{local_path.name}"
            try:
                exists = await self._transport.path_exists(remote_bundle)
                if not exists:
                    await self._transport.push_file(str(local_path), remote_bundle)
            except Exception as exc:
                raise TransportUnavailableError(
                    f"driver bundle deployment failed ({type(exc).__name__})"
                ) from exc
            self._remote_bundle_path = remote_bundle
            return remote_bundle

    async def _invalidate_bundle(self, expected: str) -> None:
        async with self._bundle_lock:
            if self._remote_bundle_path == expected:
                self._remote_bundle_path = None

    async def _run_remote(
        self,
        command: str,
        *,
        timeout: float,
        input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        try:
            rc, out, err = await self._transport.run(
                command,
                timeout=timeout,
                input_bytes=input_bytes,
            )
        except Exception as exc:
            raise TransportUnavailableError(
                f"remote exec failed ({type(exc).__name__})"
            ) from exc
        return int(rc), str(out), str(err)

    async def is_target_awake(self) -> bool | None:
        is_running = getattr(self._transport, "is_running", None)
        if not callable(is_running):
            return None
        try:
            return bool(await is_running())
        except Exception as exc:
            raise TransportUnavailableError(
                f"target awake check failed ({type(exc).__name__})"
            ) from exc

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        bundle = await self._ensure_bundle()
        try:
            command = far_side_v2.list_command(bundle, session_id)
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid list arguments: {exc.code}") from None
        rc, out, _err = await self._run_remote(command, timeout=self._list_timeout_s)
        try:
            listing = far_side_v2.parse_list(rc, out, session_id=session_id)
        except far_side_v2.FarSideRefusal as refusal:
            if refusal.code == "bad-session":
                raise ValueError("invalid session_id") from None
            raise TransportUnavailableError(f"registration-list-{refusal.code}") from None
        except far_side_v2.FarSideError as exc:
            if exc.code == "no-reply":
                await self._invalidate_bundle(bundle)
            raise TransportUnavailableError(f"registration-list-{exc.code}") from None

        registrations: list[HostRegistration] = []
        for hint in listing.hints:
            reg = registration_from_driver_hint(
                hint,
                session_id=session_id,
                instance=listing.instance,
            )
            if reg is not None:
                registrations.append(reg)
        return registrations

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        try:
            config = self._transport.ssh_config()
            if self._forward_factory is not None:
                forward = self._forward_factory(config, reg.remote_port)
            else:
                from ssh_manager import LocalForward

                reverse_fn = getattr(self._transport, "reverse_forwards", None)
                reverse = list(reverse_fn() or []) if callable(reverse_fn) else []
                forward = LocalForward(config, reg.remote_port, reverse_forwards=reverse)
            local_port = await forward.establish()
        except Exception as exc:
            raise TransportUnavailableError(
                f"tunnel establish failed for remote port {reg.remote_port} ({type(exc).__name__})"
            ) from exc
        return ForwardTunnel(_forward=forward, local_host="127.0.0.1", local_port=int(local_port))

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        try:
            stdin = far_side_v2.launch_input(secret_hex)
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid launch secret: {exc.code}") from None
        _validate_env_overrides(env)

        bundle = await self._ensure_bundle()
        try:
            prep_cmd = far_side_v2.prepare_command(bundle, session_id)
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid session_id: {exc.code}") from None

        rc, out, _err = await self._run_remote(prep_cmd, timeout=self._prepare_timeout_s)
        try:
            prepared = far_side_v2.parse_prepare(rc, out, session_id=session_id)
        except far_side_v2.FarSideRefusal as refusal:
            if refusal.code in _LAUNCH_REFUSAL_CODES:
                raise RuntimeError(f"driver prepare refused: {refusal.code}") from None
            raise TransportUnavailableError(f"driver prepare failed: {refusal.code}") from None
        except far_side_v2.FarSideError as exc:
            if exc.code == "no-reply":
                await self._invalidate_bundle(bundle)
            raise TransportUnavailableError(f"driver prepare failed: {exc.code}") from None

        try:
            raw_launch_cmd = far_side_v2.launch_command(
                bundle,
                session_id,
                launch_id,
                prepared.instance,
                self._child_argv,
                cwd=self._cwd,
                policy_context=self._policy_context,
            )
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid launch arguments: {exc.code}") from None

        wrapped_cmd = wrap_login_shell(_prefix_posix_env(raw_launch_cmd, env))
        rc, out, _err = await self._run_remote(
            wrapped_cmd,
            timeout=self._launch_timeout_s,
            input_bytes=stdin,
        )
        boot_id = str(prepared.instance["boot_id"])
        outcome = far_side_v2.parse_launch(rc, out, launch_id=launch_id, boot_id=boot_id)
        if isinstance(outcome, far_side_v2.LaunchFailure):
            if outcome.code in _LAUNCH_REFUSAL_CODES:
                raise RuntimeError(f"driver launch refused: {outcome.code}")
            raise TransportUnavailableError(f"driver launch unsettled: {outcome.code}")

        self._secrets[(session_id, launch_id)] = secret_hex
        raw_pidns = prepared.instance.get("pidns")
        pidns = raw_pidns if isinstance(raw_pidns, str) and raw_pidns.strip() else None
        return HostRegistration(
            session_id=session_id,
            launch_id=outcome.launch_id,
            remote_port=outcome.port,
            host_pid=outcome.host_pid,
            host_start_ticks=outcome.host_start_ticks,
            boot_id=outcome.boot_id,
            pidns=pidns,
            host="127.0.0.1",
            protocol_version=2,
        )

    async def stop_host(self, reg: HostRegistration) -> bool:
        secret_hex = self._lookup_secret(reg.session_id, reg.launch_id)
        if secret_hex is not None and reg.host_start_ticks is not None and reg.boot_id is not None:
            tunnel = await self.open_tunnel(reg)
            unavailable = False
            try:
                complete = await _terminate_via_protocol(
                    tunnel.local_host,
                    tunnel.local_port,
                    reg,
                    secret_hex,
                    timeout=self._terminate_timeout_s,
                )
                if complete:
                    self._secrets.pop((reg.session_id, reg.launch_id), None)
                    return True
                return False
            except far_side_v2.FarSideError as exc:
                if exc.code != "unavailable":
                    return False
                unavailable = True
            finally:
                await tunnel.close()
            if unavailable:
                regs = await self.list_registrations(reg.session_id)
                if select_registration(
                    regs,
                    session_id=reg.session_id,
                    preferred_launch_id=reg.launch_id,
                ) is None:
                    self._secrets.pop((reg.session_id, reg.launch_id), None)
                    return True
                return False

        regs = await self.list_registrations(reg.session_id)
        if select_registration(
            regs,
            session_id=reg.session_id,
            preferred_launch_id=reg.launch_id,
        ) is None:
            self._secrets.pop((reg.session_id, reg.launch_id), None)
            return True
        return False


class LocalDriverVenueTransport:
    """Local loopback ``VenueTransport`` driving the standalone Copilot Driver ``.pyz`` bundle."""

    def __init__(
        self,
        *,
        child_argv: Sequence[str],
        venue_id: str = "local",
        cwd: str | None = None,
        policy_context: str | None = None,
        bundle_path: Path | str | None = None,
        bundle_builder: BundleBuilder | None = None,
        python_executable: str = sys.executable,
        base_env: Mapping[str, str] | None = None,
        capabilities: VenueCapabilities | None = None,
        secret_lookup: SecretLookup | None = None,
        prepare_timeout_s: float = 30.0,
        list_timeout_s: float = 30.0,
        launch_timeout_s: float = 90.0,
        terminate_timeout_s: float = far_side_client.TERMINATE_TIMEOUT_S,
        local_stop_wait_s: float = 5.0,
    ) -> None:
        if not child_argv or not all(isinstance(arg, str) and arg for arg in child_argv):
            raise ValueError("child_argv must be a non-empty sequence of non-empty strings")
        self._venue_id = venue_id
        self._child_argv = tuple(child_argv)
        self._cwd = cwd
        self._policy_context = policy_context
        self._bundle_path = Path(bundle_path) if bundle_path is not None else None
        self._bundle_builder = bundle_builder or _default_bundle_builder
        self._python_executable = python_executable
        self._base_env = dict(base_env) if base_env is not None else None
        self._capabilities = capabilities or VenueCapabilities(
            allow_passive_probe=True,
            allow_wake_on_reconcile=True,
        )
        self._secret_lookup = secret_lookup
        self._prepare_timeout_s = prepare_timeout_s
        self._list_timeout_s = list_timeout_s
        self._launch_timeout_s = launch_timeout_s
        self._terminate_timeout_s = terminate_timeout_s
        self._local_stop_wait_s = local_stop_wait_s
        self._bundle_lock = asyncio.Lock()
        self._secrets: dict[tuple[str, str], str] = {}

    @property
    def venue_id(self) -> str:
        return self._venue_id

    @property
    def capabilities(self) -> VenueCapabilities:
        return self._capabilities

    def register_secret(self, session_id: str, launch_id: str, secret_hex: str) -> None:
        """Register a launch secret so ``stop_host`` can authenticate after a restart."""
        self._secrets[(session_id, launch_id)] = secret_hex

    def _lookup_secret(self, session_id: str, launch_id: str) -> str | None:
        if self._secret_lookup is not None:
            found = self._secret_lookup(session_id, launch_id)
            if found:
                return found
        return self._secrets.get((session_id, launch_id))

    async def _ensure_bundle(self) -> Path:
        async with self._bundle_lock:
            if self._bundle_path is not None and self._bundle_path.exists():
                return self._bundle_path
            try:
                path, _sha = await asyncio.to_thread(self._bundle_builder)
            except Exception as exc:
                raise TransportUnavailableError(
                    f"local driver bundle build failed ({type(exc).__name__})"
                ) from exc
            self._bundle_path = Path(path)
            return self._bundle_path

    def _subprocess_env(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in _SCRUBBED_LOCAL_ENV
        }
        if self._base_env is not None:
            env.update(self._base_env)
        for key, value in _validate_env_overrides(extra):
            env[key] = value
        return env

    async def _run_bundle(
        self,
        args: Sequence[str],
        *,
        timeout: float,
        input_bytes: bytes | None = None,
        env: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str]:
        bundle = await self._ensure_bundle()
        argv = [self._python_executable, "-I", "-S", str(bundle), *args]
        proc_env = self._subprocess_env(env)
        stdin_pipe = (
            asyncio.subprocess.PIPE
            if input_bytes is not None
            else asyncio.subprocess.DEVNULL
        )
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=stdin_pipe,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=proc_env,
                creationflags=no_window_flags(),
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            raise TransportUnavailableError(
                f"local driver spawn failed ({type(exc).__name__})"
            ) from exc
        try:
            out_b, err_b = await asyncio.wait_for(
                proc.communicate(input_bytes) if input_bytes is not None else proc.communicate(),
                timeout=timeout,
            )
        except (TimeoutError, asyncio.TimeoutError) as exc:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            raise TransportUnavailableError(
                f"local driver command timed out after {timeout:.1f}s"
            ) from exc
        except BaseException:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, OSError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
            raise
        return (
            int(proc.returncode or 0),
            out_b.decode("utf-8", errors="replace"),
            err_b.decode("utf-8", errors="replace"),
        )

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        # Validate session_id grammar before spawning.
        try:
            far_side_v2.list_command("bundle.pyz", session_id)
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid session_id: {exc.code}") from None
        rc, out, _err = await self._run_bundle(
            ["--list-registrations", f"--session={session_id}"],
            timeout=self._list_timeout_s,
        )
        try:
            listing = far_side_v2.parse_list(rc, out, session_id=session_id)
        except far_side_v2.FarSideRefusal as refusal:
            if refusal.code == "bad-session":
                raise ValueError("invalid session_id") from None
            raise TransportUnavailableError(f"registration-list-{refusal.code}") from None
        except far_side_v2.FarSideError as exc:
            raise TransportUnavailableError(f"registration-list-{exc.code}") from None

        registrations: list[HostRegistration] = []
        for hint in listing.hints:
            reg = registration_from_driver_hint(
                hint,
                session_id=session_id,
                instance=listing.instance,
            )
            if reg is not None:
                registrations.append(reg)
        return registrations

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        return DirectTunnel(local_host=reg.host or "127.0.0.1", local_port=reg.remote_port)

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        try:
            stdin = far_side_v2.launch_input(secret_hex)
            far_side_v2.prepare_command("bundle.pyz", session_id)
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid launch arguments: {exc.code}") from None
        _validate_env_overrides(env)

        rc, out, _err = await self._run_bundle(
            ["--prepare-launch", f"--session={session_id}"],
            timeout=self._prepare_timeout_s,
            env=env,
        )
        try:
            prepared = far_side_v2.parse_prepare(rc, out, session_id=session_id)
        except far_side_v2.FarSideRefusal as refusal:
            if refusal.code in _LAUNCH_REFUSAL_CODES:
                raise RuntimeError(f"driver prepare refused: {refusal.code}") from None
            raise TransportUnavailableError(f"driver prepare failed: {refusal.code}") from None
        except far_side_v2.FarSideError as exc:
            raise TransportUnavailableError(f"driver prepare failed: {exc.code}") from None

        # Validate recorded instance + launch_id arguments using far_side_v2.
        try:
            far_side_v2.launch_command(
                "bundle.pyz",
                session_id,
                launch_id,
                prepared.instance,
                self._child_argv,
                cwd=self._cwd,
                policy_context=self._policy_context,
            )
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid launch arguments: {exc.code}") from None

        init_start = prepared.instance["init_start"]
        args = [
            "--launch-v2",
            f"--session={session_id}",
            f"--launch-id={launch_id}",
            f"--boot-id={prepared.instance['boot_id']}",
            f"--pidns={prepared.instance['pidns']}",
            f"--dir-token={prepared.instance['dir_token']}",
            f"--init-start={'none' if init_start is None else init_start}",
        ]
        if self._cwd is not None:
            args.append(f"--cwd={self._cwd}")
        if self._policy_context is not None:
            args.append(f"--repository-policy-context={self._policy_context}")
        args.extend(["--", *self._child_argv])

        rc, out, _err = await self._run_bundle(
            args,
            timeout=self._launch_timeout_s,
            input_bytes=stdin,
            env=env,
        )
        boot_id = str(prepared.instance["boot_id"])
        outcome = far_side_v2.parse_launch(rc, out, launch_id=launch_id, boot_id=boot_id)
        if isinstance(outcome, far_side_v2.LaunchFailure):
            if outcome.code in _LAUNCH_REFUSAL_CODES:
                raise RuntimeError(f"driver launch refused: {outcome.code}")
            raise TransportUnavailableError(f"driver launch unsettled: {outcome.code}")

        self._secrets[(session_id, launch_id)] = secret_hex
        raw_pidns = prepared.instance.get("pidns")
        pidns = raw_pidns if isinstance(raw_pidns, str) and raw_pidns.strip() else None
        return HostRegistration(
            session_id=session_id,
            launch_id=outcome.launch_id,
            remote_port=outcome.port,
            host_pid=outcome.host_pid,
            host_start_ticks=outcome.host_start_ticks,
            boot_id=outcome.boot_id,
            pidns=pidns,
            host="127.0.0.1",
            protocol_version=2,
        )

    async def stop_host(self, reg: HostRegistration) -> bool:
        secret_hex = self._lookup_secret(reg.session_id, reg.launch_id)
        if secret_hex is not None and reg.host_start_ticks is not None and reg.boot_id is not None:
            try:
                complete = await _terminate_via_protocol(
                    reg.host or "127.0.0.1",
                    reg.remote_port,
                    reg,
                    secret_hex,
                    timeout=self._terminate_timeout_s,
                )
            except far_side_v2.FarSideError:
                complete = False
            if complete:
                self._secrets.pop((reg.session_id, reg.launch_id), None)
                return True

        stopped = await _stop_local_pid_verified(reg, wait_s=self._local_stop_wait_s)
        if stopped:
            self._secrets.pop((reg.session_id, reg.launch_id), None)
        return stopped
