"""Concrete Copilot Driver ``VenueTransport`` adapter for remote venues.

``DriverRemoteVenueTransport`` (Container, CodeSpace, Mesh SSH) speaks the
standalone Copilot Driver v2 registration and launch contract
(``--prepare-launch``, ``--list-registrations``, ``--launch-v2``, and
``far_side_client.terminate``) with private per-user bundle verification and
retained tunnel cleanup, without duplicating custody state machines.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import shlex
import stat
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from remote_login_shell import is_posix_login_shell, wrap_login_shell

from agent_bridge.session_host import far_side_client, far_side_v2
from agent_bridge.session_host.deferred_cleanup import DeferredCleanup

from .end_observer import ObserverBundle, ensure_bundle
from .launch_input import dispatch_remote_launch
from .transports import (
    REMOTE_PID_OBSERVER,
    HostRegistration,
    LaunchNotStarted,
    TransportUnavailableError,
    TunnelHandle,
    VenueCapabilities,
    registration_from_driver_hint,
    select_registration,
    tunnel_dial,
)

if TYPE_CHECKING:
    from ssh_manager import UnixEndpoint

log = logging.getLogger("agent-bridge.core-v2.driver-transport")

BundleBuilder = Callable[[], tuple[Path, str]]
ForwardFactory = Callable[[Any, int], Any]
RelayFactory = Callable[[Any, list[str]], list[Any]]
SecretLookup = Callable[[str, str], str | None]

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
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
_USER_CACHE_DIR_SUFFIX = ".cache/agent-bridge/session-host"

_VERIFY_BUNDLE_SCRIPT = (
    "import hashlib,os,stat,sys\n"
    "d,name,sz,sha=sys.argv[1],sys.argv[2],int(sys.argv[3]),sys.argv[4]\n"
    "uid=os.geteuid()\n"
    "try:\n"
    " dfd=os.open(d,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)\n"
    "except FileNotFoundError:\n"
    " print('MISSING');raise SystemExit(0)\n"
    "except OSError:\n"
    " print('DIR_UNSAFE');raise SystemExit(0)\n"
    "try:\n"
    " dst=os.fstat(dfd)\n"
    " if dst.st_uid!=uid or (dst.st_mode&0o077):\n"
    "  print('DIR_UNSAFE');raise SystemExit(0)\n"
    " try:\n"
    "  ffd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=dfd)\n"
    " except FileNotFoundError:\n"
    "  print('MISSING');raise SystemExit(0)\n"
    " except OSError:\n"
    "  print('MISMATCH');raise SystemExit(0)\n"
    " try:\n"
    "  fst=os.fstat(ffd)\n"
    "  bad=not stat.S_ISREG(fst.st_mode) or fst.st_uid!=uid\n"
    "  if bad or (fst.st_mode&0o077) or fst.st_size!=sz:\n"
    "   print('MISMATCH');raise SystemExit(0)\n"
    "  h=hashlib.sha256()\n"
    "  with os.fdopen(ffd,'rb') as fh:\n"
    "   ffd=-1\n"
    "   for chunk in iter(lambda:fh.read(65536),b''):h.update(chunk)\n"
    "  print('MATCH' if h.hexdigest()==sha else 'MISMATCH')\n"
    " finally:\n"
    "  if ffd>=0:os.close(ffd)\n"
    "finally:\n"
    " os.close(dfd)\n"
)

_PREPARE_CACHE_DIR_SCRIPT = (
    "import os,sys\n"
    "d=sys.argv[1];uid=os.geteuid()\n"
    "os.makedirs(d,mode=0o700,exist_ok=True)\n"
    "dfd=os.open(d,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)\n"
    "try:\n"
    " st=os.fstat(dfd)\n"
    " if st.st_uid!=uid:raise SystemExit(2)\n"
    " if st.st_mode&0o077:os.fchmod(dfd,0o700)\n"
    "finally:\n"
    " os.close(dfd)\n"
    "print('OK')\n"
)

_PROMOTE_BUNDLE_SCRIPT = (
    "import hashlib,os,stat,sys\n"
    "d,tmp,final,sz,sha=sys.argv[1],sys.argv[2],sys.argv[3],int(sys.argv[4]),sys.argv[5]\n"
    "uid=os.geteuid()\n"
    "dfd=os.open(d,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)\n"
    "try:\n"
    " dst=os.fstat(dfd)\n"
    " if dst.st_uid!=uid or (dst.st_mode&0o077):raise SystemExit(2)\n"
    " ffd=os.open(tmp,os.O_RDONLY|os.O_NOFOLLOW,dir_fd=dfd)\n"
    " ok=False\n"
    " try:\n"
    "  fst=os.fstat(ffd)\n"
    "  if stat.S_ISREG(fst.st_mode) and fst.st_uid==uid and fst.st_size==sz:\n"
    "   os.fchmod(ffd,0o600)\n"
    "   h=hashlib.sha256()\n"
    "   with os.fdopen(ffd,'rb') as fh:\n"
    "    ffd=-1\n"
    "    for chunk in iter(lambda:fh.read(65536),b''):h.update(chunk)\n"
    "   ok=h.hexdigest()==sha\n"
    " finally:\n"
    "  if ffd>=0:os.close(ffd)\n"
    " if not ok:\n"
    "  try:os.unlink(tmp,dir_fd=dfd)\n"
    "  except OSError:pass\n"
    "  raise SystemExit(3)\n"
    " os.replace(tmp,final,src_dir_fd=dfd,dst_dir_fd=dfd)\n"
    " print('INSTALLED')\n"
    "finally:\n"
    " os.close(dfd)\n"
)


def _file_size_and_sha256(path: Path) -> tuple[int, str]:
    data = path.read_bytes()
    return len(data), hashlib.sha256(data).hexdigest()


def _python_inline_cmd(script: str, *args: str) -> str:
    return " ".join(shlex.quote(part) for part in ("python3", "-I", "-S", "-c", script, *args))


def _registrations_from_listing(
    listing: far_side_v2.Listing,
    *,
    session_id: str,
    require_complete: bool = False,
) -> list[HostRegistration]:
    raw_boot = listing.instance.get("boot_id")
    current_boot = raw_boot if isinstance(raw_boot, str) and raw_boot.strip() else None
    if require_complete and (current_boot is None or not listing.instance.get("pidns")):
        raise TransportUnavailableError("registration-list-instance-unreadable")
    registrations: list[HostRegistration] = []
    for hint in listing.hints:
        reg = registration_from_driver_hint(
            hint,
            session_id=session_id,
            instance=listing.instance,
        )
        if reg is None:
            if require_complete:
                raise TransportUnavailableError("registration-list-bad-registration")
            continue
        if current_boot is not None and reg.boot_id != current_boot:
            continue
        registrations.append(reg)
    return registrations


def _default_private_bundle_cache_dir() -> Path:
    """Return a private per-user local cache directory (never shared ``/tmp``)."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "agent-bridge" / "driver-bundles"
    return Path.home() / ".cache" / "agent-bridge" / "driver-bundles"


def _ensure_private_local_dir(path: Path) -> None:
    """Ensure ``path`` exists as a private user-owned directory (POSIX 0700, no symlink)."""
    if sys.platform == "win32":
        path.mkdir(parents=True, exist_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dfd = os.open(path, flags)
    except OSError as exc:
        raise PermissionError("local driver bundle cache directory is unsafe") from exc
    try:
        st = os.fstat(dfd)
        uid = os.geteuid() if hasattr(os, "geteuid") else st.st_uid
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or (st.st_mode & 0o077):
            raise PermissionError(
                "local driver bundle cache directory failed ownership/mode check"
            )
    finally:
        os.close(dfd)


def _verify_private_local_bundle_file(path: Path) -> None:
    """Verify ``path`` is a regular, non-symlink, user-owned 0600 file on POSIX."""
    if sys.platform == "win32":
        if not path.is_file():
            raise PermissionError("local driver bundle file is missing")
        return
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        ffd = os.open(path, flags)
    except OSError as exc:
        raise PermissionError("local driver bundle file is unsafe") from exc
    try:
        st = os.fstat(ffd)
        uid = os.geteuid() if hasattr(os, "geteuid") else st.st_uid
        if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or (st.st_mode & 0o077):
            raise PermissionError("local driver bundle file failed ownership/mode check")
    finally:
        os.close(ffd)


def _build_verified_local_bundle(
    cache_dir: Path | None = None,
    *,
    builder: Callable[[Path], tuple[Path, str]] | None = None,
) -> tuple[Path, str]:
    """Build or reuse the Driver ``.pyz`` inside an ownership-checked private local cache."""
    dest = cache_dir if cache_dir is not None else _default_private_bundle_cache_dir()
    _ensure_private_local_dir(dest)
    if builder is None:
        from agent_remote_driver.session_host.bundle import build_session_host_bundle

        out_path, sha = build_session_host_bundle(dest_dir=dest)
    else:
        out_path, sha = builder(dest)
    bundle_path = Path(out_path)
    _verify_private_local_bundle_file(bundle_path)
    return bundle_path, sha


def _default_bundle_builder() -> tuple[Path, str]:
    return _build_verified_local_bundle()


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


async def _terminate_via_protocol(
    connect_host: str | UnixEndpoint,
    connect_port: int | None,
    reg: HostRegistration,
    secret_hex: str,
    *,
    timeout: float,
    before_dispatch: far_side_client.StopDispatch | None = None,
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
    kwargs: dict[str, Any] = {"timeout": timeout}
    if before_dispatch is not None:
        kwargs["exact_dispatch"] = before_dispatch
    status, remaining = await far_side_client.terminate(connect_host, connect_port, auth, expected, **kwargs)
    return status == "complete" and remaining == 0


@dataclass
class ForwardTunnel:
    """``TunnelHandle`` wrapper around an ``ssh_manager.LocalForward`` instance."""

    _forward: Any = field(repr=False)
    local_host: str
    local_port: int
    on_close: Callable[[], None] | None = field(default=None, repr=False)
    _closed: bool = field(default=False, init=False, repr=False)

    async def close(self) -> None:
        if self._closed:
            return
        await self._forward.cancel()
        self._closed = True
        if self.on_close is not None:
            self.on_close()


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
        login_shell: str | None = None,
        base_env: Mapping[str, str] | None = None,
        capabilities: VenueCapabilities | None = None,
        bundle_builder: BundleBuilder | None = None,
        forward_factory: ForwardFactory | None = None,
        relay_factory: RelayFactory | None = None,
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
        self._base_env: dict[str, str] = dict(base_env or {})
        _validate_env_overrides(self._base_env or None)
        raw_shell = (
            login_shell
            if login_shell is not None
            else getattr(transport, "ssh_shell", None)
        )
        if raw_shell is not None:
            normalized = raw_shell.strip().lower() if isinstance(raw_shell, str) else ""
            if not is_posix_login_shell(normalized):
                raise ValueError(f"unsupported POSIX login shell: {raw_shell!r}")
            self._login_shell: str | None = normalized
        else:
            self._login_shell = None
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
        self._relay_factory = relay_factory
        self._secret_lookup = secret_lookup
        self._prepare_timeout_s = prepare_timeout_s
        self._list_timeout_s = list_timeout_s
        self._launch_timeout_s = launch_timeout_s
        self._terminate_timeout_s = terminate_timeout_s
        self._bundle_lock = asyncio.Lock()
        self._remote_bundle_path: str | None = None
        self.end_observer: ObserverBundle | None = None
        self._secrets: dict[tuple[str, str], str] = {}
        self._stop_forward_witnesses: dict[str, dict[str, object]] = {}
        self._admitted_generated_forwards: dict[int, tuple[object, TunnelHandle, HostRegistration]] = {}
        self._readback_cleanup = DeferredCleanup()
        self._readback_export_lock = asyncio.Lock()
        self._readback_probe_lock = asyncio.Lock()
        self._retained_readback_tunnels: dict[int, tuple[str, TunnelHandle]] = {}
        self._unclosed_tunnels: dict[str, list[TunnelHandle]] = {}
        self._closing = False
        self._close_task: asyncio.Task[None] | None = None
        self._cleanup_locks: dict[str, list[Any]] = {}
        self._relay_lock = asyncio.Lock()
        self._relays: dict[str, Any] = {}
        self._unclosed_relays: list[Any] = []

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

    def _borrow_cleanup_lock(self, session_id: str) -> asyncio.Lock:
        entry = self._cleanup_locks.get(session_id)
        if entry is None:
            lock = asyncio.Lock()
            self._cleanup_locks[session_id] = [lock, 1]
            return lock
        entry[1] = int(entry[1]) + 1
        lock_obj: asyncio.Lock = entry[0]
        return lock_obj

    def _release_cleanup_lock(self, session_id: str) -> None:
        entry = self._cleanup_locks.get(session_id)
        if entry is None:
            return
        remaining = int(entry[1]) - 1
        if remaining <= 0:
            self._cleanup_locks.pop(session_id, None)
        else:
            entry[1] = remaining

    def _retain_tunnel(self, session_id: str, tunnel: TunnelHandle) -> None:
        bucket = self._unclosed_tunnels.setdefault(session_id, [])
        if tunnel not in bucket:
            bucket.append(tunnel)

    async def _close_or_retain(self, session_id: str, tunnel: TunnelHandle) -> bool:
        try:
            await tunnel.close()
            return True
        except Exception:
            self._retain_tunnel(session_id, tunnel)
            return False
        except BaseException:
            self._retain_tunnel(session_id, tunnel)
            raise

    async def _settle_unclosed_tunnels(self, session_id: str) -> bool:
        lock = self._borrow_cleanup_lock(session_id)
        try:
            async with lock:
                return await self._settle_tunnels_locked(session_id)
        finally:
            self._release_cleanup_lock(session_id)

    async def _settle_tunnels_locked(self, session_id: str) -> bool:
        for tunnel in tuple(self._unclosed_tunnels.get(session_id, ())):
            if await self._close_or_retain(session_id, tunnel):
                bucket = self._unclosed_tunnels[session_id]
                bucket.remove(tunnel)
                if not bucket:
                    del self._unclosed_tunnels[session_id]
        return not self._unclosed_tunnels.get(session_id)

    async def close_pending_tunnels(self) -> None:
        """Retry cleanup for any retained unclosed tunnels from prior ``stop_host`` calls."""
        for session_id in list(self._unclosed_tunnels):
            await self._settle_unclosed_tunnels(session_id)

    def _retain_relay(self, relay: Any) -> None:
        if relay not in self._unclosed_relays:
            self._unclosed_relays.append(relay)

    async def _stop_or_retain_relay(self, relay: Any) -> bool:
        try:
            await relay.stop()
            return True
        except Exception:
            self._retain_relay(relay)
            return False
        except BaseException:
            self._retain_relay(relay)
            raise

    async def _settle_unclosed_relays_locked(self) -> bool:
        all_closed = True
        for relay in list(self._unclosed_relays):
            try:
                await relay.stop()
            except Exception:
                all_closed = False
            else:
                if relay in self._unclosed_relays:
                    self._unclosed_relays.remove(relay)
        return all_closed and not self._unclosed_relays

    async def ensure_relays(self) -> None:
        """Start or restart retired venue-level credential relays independently of tunnels."""
        async with self._relay_lock:
            if not await self._settle_unclosed_relays_locked():
                raise TransportUnavailableError("pending-relay-cleanup")
            reverse_fn = getattr(self._transport, "reverse_forwards", None)
            reverse = list(dict.fromkeys(reverse_fn() or [])) if callable(reverse_fn) else []
            if not reverse:
                return

            # Retire any supervisors that stopped (e.g. after a CodeSpace stop/resume).
            retired_specs = [
                spec
                for spec, relay in list(self._relays.items())
                if bool(getattr(relay, "retired", False))
            ]
            for spec in retired_specs:
                old = self._relays.pop(spec)
                await self._stop_or_retain_relay(old)
            if self._unclosed_relays:
                raise TransportUnavailableError("pending-relay-cleanup")

            missing_specs = [spec for spec in reverse if spec not in self._relays]
            if not missing_specs:
                return
            try:
                for ensure_name in ("ensure_gh_env", "ensure_route"):
                    ensure_fn = getattr(self._transport, ensure_name, None)
                    if callable(ensure_fn):
                        await ensure_fn()
                config = self._transport.ssh_config()
                if self._relay_factory is not None:
                    new_relays = list(self._relay_factory(config, missing_specs))
                else:
                    from agent_bridge.session_host.endpoints import (
                        relay_forwards_from_ssh_config,
                    )

                    gate = getattr(self._transport, "reconnect_allowed", None)
                    new_relays = list(
                        relay_forwards_from_ssh_config(
                            config,
                            missing_specs,
                            reconnect_gate=gate if callable(gate) else None,
                            config_provider=self._transport.ssh_config,
                            redact_diagnostics=self._boundary == "ssh",
                        )
                    )
            except Exception as exc:
                raise TransportUnavailableError(
                    f"credential relay setup failed ({type(exc).__name__})"
                ) from None
            if len(new_relays) != len(missing_specs):
                raise TransportUnavailableError("credential relay factory count mismatch")

            started: list[tuple[str, Any]] = []
            for spec, relay in zip(missing_specs, new_relays, strict=True):
                try:
                    await relay.start()
                    started.append((spec, relay))
                except BaseException as exc:
                    # Roll back every newly started relay plus the failing relay itself.
                    rollback = [r for _s, r in started] + [relay]
                    for idx, item in enumerate(rollback):
                        try:
                            await self._stop_or_retain_relay(item)
                        except BaseException:
                            for rest in rollback[idx + 1:]:
                                self._retain_relay(rest)
                            raise
                    if isinstance(exc, Exception):
                        raise TransportUnavailableError(
                            f"credential relay start failed ({type(exc).__name__})"
                        ) from None
                    raise
            for spec, relay in started:
                self._relays[spec] = relay

    async def close_relays(self) -> None:
        """Stop all active and retained venue-level shared credential relays."""
        async with self._relay_lock:
            for spec in list(self._relays):
                self._retain_relay(self._relays.pop(spec))
            first_error: BaseException | None = None
            for relay in list(self._unclosed_relays):
                try:
                    await relay.stop()
                except Exception as exc:
                    if first_error is None:
                        first_error = exc
                else:
                    if relay in self._unclosed_relays:
                        self._unclosed_relays.remove(relay)
            if first_error is not None:
                raise first_error

    async def aclose(self) -> None:
        from .mesh_profile import close_venue_transport
        await close_venue_transport(self)

    async def _resolve_remote_dir(self) -> str:
        if self._remote_dir is not None:
            return self._remote_dir
        home_fn = getattr(self._transport, "home_dir", None)
        if not callable(home_fn):
            raise TransportUnavailableError("remote user cache directory unavailable")
        try:
            home = str(await home_fn()).rstrip("/")
        except Exception as exc:
            raise TransportUnavailableError(
                f"remote home resolution failed ({type(exc).__name__})"
            ) from None
        if not home.startswith("/"):
            raise TransportUnavailableError("remote home resolution returned non-absolute path")
        self._remote_dir = f"{home}/{_USER_CACHE_DIR_SUFFIX}"
        return self._remote_dir

    async def _verify_remote_bundle(
        self,
        remote_dir: str,
        bundle_name: str,
        size: int,
        sha256: str,
    ) -> str:
        cmd = _python_inline_cmd(_VERIFY_BUNDLE_SCRIPT, remote_dir, bundle_name, str(size), sha256)
        rc, out, _err = await self._run_remote(cmd, timeout=self._list_timeout_s)
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        verdict = lines[-1] if rc == 0 and lines else ""
        if verdict in {"MATCH", "MISSING", "MISMATCH", "DIR_UNSAFE"}:
            return verdict
        raise TransportUnavailableError("remote bundle verification returned an unusable reply")

    async def _install_remote_bundle(
        self,
        local_path: Path,
        remote_dir: str,
        size: int,
        sha256: str,
    ) -> str:
        prep_cmd = _python_inline_cmd(_PREPARE_CACHE_DIR_SCRIPT, remote_dir)
        rc, out, _err = await self._run_remote(prep_cmd, timeout=self._prepare_timeout_s)
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        if rc != 0 or not lines or lines[-1] != "OK":
            raise TransportUnavailableError(
                "remote bundle cache directory failed ownership/permission check"
            )
        tmp_name = f".tmp-{local_path.name}-{secrets.token_hex(8)}"
        tmp_remote = f"{remote_dir}/{tmp_name}"
        try:
            await self._transport.push_file(str(local_path), tmp_remote)
        except Exception as exc:
            raise TransportUnavailableError(
                f"driver bundle deployment failed ({type(exc).__name__})"
            ) from None
        promote_cmd = _python_inline_cmd(
            _PROMOTE_BUNDLE_SCRIPT,
            remote_dir,
            tmp_name,
            local_path.name,
            str(size),
            sha256,
        )
        rc, out, _err = await self._run_remote(promote_cmd, timeout=self._prepare_timeout_s)
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        if rc != 0 or not lines or lines[-1] != "INSTALLED":
            raise TransportUnavailableError("remote bundle verification failed after upload")
        return f"{remote_dir}/{local_path.name}"

    async def _ensure_bundle(self, *, read_only: bool = False) -> str:
        return await ensure_bundle(self, read_only=read_only)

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
        before_input: Callable[[], Awaitable[None]] | None = None,
    ) -> tuple[int, str, str]:
        admission = {"before_input": before_input} if before_input is not None else {}
        try:
            rc, out, err = await self._transport.run(command, timeout=timeout, input_bytes=input_bytes, **admission)
        except Exception as exc:
            raise TransportUnavailableError(
                f"remote exec failed ({type(exc).__name__})"
            ) from None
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
            ) from None

    async def _filter_live_remote_registrations(
        self,
        registrations: list[HostRegistration],
        *, pin_instance: bool = False, allow_reboot: bool = False,
    ) -> list[HostRegistration]:
        """Exclude conclusively dead/reused same-boot PIDs while preserving UNKNOWN."""
        if not registrations:
            return []
        specs = [
            f"{reg.host_pid}:{'' if reg.host_start_ticks is None else reg.host_start_ticks}"
            + (f":{reg.boot_id}:{reg.pidns}" if pin_instance else "")
            for reg in registrations
        ]
        cmd = _python_inline_cmd(REMOTE_PID_OBSERVER, *specs)
        try:
            rc, out, _err = await self._run_remote(cmd, timeout=self._list_timeout_s)
        except TransportUnavailableError:
            return registrations
        lines = [line.strip() for line in out.splitlines() if line.strip()]
        if rc != 0 or len(lines) < len(registrations):
            return registrations
        verdicts = lines[-len(registrations):]
        if any(verdict not in {"ALIVE", "DEAD", "UNKNOWN", "REBOOT"} for verdict in verdicts):
            return registrations
        absent = {"DEAD", "REBOOT"} if allow_reboot else {"DEAD"}
        return [reg for reg, verdict in zip(registrations, verdicts, strict=True) if verdict not in absent]

    async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
        return await self.list_registrations(session_id, require_complete=True)

    async def list_registrations(self, session_id: str, *, require_complete: bool = False) -> list[HostRegistration]:
        bundle = await self._ensure_bundle(read_only=True) if require_complete else await self._ensure_bundle()
        try:
            command = far_side_v2.list_command(bundle, session_id, require_complete=require_complete)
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

        regs = _registrations_from_listing(listing, session_id=session_id, require_complete=require_complete)
        # A dead registrar can still have an undrained child; only its own drain removes the claim.
        return regs if require_complete else await self._filter_live_remote_registrations(regs)

    async def _open_forward(
        self, reg: HostRegistration, *, caller_owned: bool = False,
        before_exec: Callable[[int, int, dict[str, object]], Awaitable[None]] | None = None,
    ) -> TunnelHandle:
        lock = self._borrow_cleanup_lock(reg.session_id)
        try:
            async with lock:
                if self._closing:
                    raise TransportUnavailableError("forward-owner-closing")
                if not await self._settle_tunnels_locked(reg.session_id):
                    raise TransportUnavailableError("pending-tunnel-cleanup")
                from .mesh_profile import establish_owned_forward

                return await establish_owned_forward(self, reg, caller_owned=caller_owned, before_exec=before_exec)
        finally:
            self._release_cleanup_lock(reg.session_id)

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        await self.ensure_relays()
        return await self._open_forward(reg)

    launch_dispatch_guard = True

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
        before_dispatch: Callable[[], Awaitable[None]] | None = None,
    ) -> HostRegistration:
        from .stop_forward_custody import require_original_ssh_venue

        require_original_ssh_venue(self._transport)
        if self._boundary in {"ssh", "container"} and self._forward_factory is None and not sys.platform.startswith("linux"):
            raise TransportUnavailableError("stop-forward-custody-unsupported")
        try:
            stdin = far_side_v2.launch_input(secret_hex)
        except far_side_v2.FarSideError as exc:
            raise ValueError(f"invalid launch secret: {exc.code}") from None
        merged_env: dict[str, str] | None = (
            {**self._base_env, **(dict(env) if env else {})}
            if (self._base_env or env)
            else None
        )
        _validate_env_overrides(merged_env)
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

        launch_cmd = _prefix_posix_env(raw_launch_cmd, merged_env)
        if self._login_shell is not None:
            launch_cmd = wrap_login_shell(launch_cmd, shell=self._login_shell)
        async def admit_launch() -> None:
            if before_dispatch is not None:
                await before_dispatch()
            self._secrets[(session_id, launch_id)] = secret_hex

        rc, out, _err = await dispatch_remote_launch(
            self._run_remote, launch_cmd, self._launch_timeout_s, stdin, admit_launch,
            guarded=getattr(self._transport, "guards_launch_input", False) is True,
        )
        boot_id = str(prepared.instance["boot_id"])
        outcome = far_side_v2.parse_launch(rc, out, launch_id=launch_id, boot_id=boot_id)
        if isinstance(outcome, far_side_v2.LaunchFailure):
            if outcome.code in _LAUNCH_REFUSAL_CODES:
                self._secrets.pop((session_id, launch_id), None)
                error_type = LaunchNotStarted if outcome.before_fork else RuntimeError
                raise error_type(f"driver launch refused: {outcome.code}")
            raise TransportUnavailableError(f"driver launch unsettled: {outcome.code}")

        raw_pidns = prepared.instance.get("pidns")
        return HostRegistration(
            session_id=session_id,
            launch_id=outcome.launch_id,
            remote_port=outcome.port,
            host_pid=outcome.host_pid,
            host_start_ticks=outcome.host_start_ticks,
            boot_id=outcome.boot_id,
            pidns=raw_pidns if isinstance(raw_pidns, str) and raw_pidns.strip() else None,
            host="127.0.0.1",
            protocol_version=2,
        )

    async def stop_exact_host(
        self, reg: HostRegistration, *, before_dispatch: far_side_client.StopDispatch,
        forward_custody: Callable[[dict[str, object] | None], Awaitable[None]] | None = None,
    ) -> bool:
        return await self.stop_host(reg, before_dispatch=before_dispatch, forward_custody=forward_custody)

    async def settle_unsent_exact_stop(self, session_id: str) -> bool:
        from .mesh_profile import settle_unsent_mesh_commands

        return await self._settle_unclosed_tunnels(session_id) and await settle_unsent_mesh_commands(self)

    def stop_forward_witness(self, session_id: str) -> dict[str, object] | None:
        return self._stop_forward_witnesses.get(session_id)

    async def confirm_end_absence(self, session_id: str, reg: HostRegistration | None) -> bool:
        from .stop_forward_custody import original_venue_is_pinned

        if not await self._settle_unclosed_tunnels(session_id):
            return False
        if reg is None:
            return True
        if reg.boot_id is None or reg.host_start_ticks is None or reg.pidns is None:
            return False
        reboot = original_venue_is_pinned(self._transport)
        if await self._filter_live_remote_registrations([reg], pin_instance=True, allow_reboot=reboot):
            return False
        return not reboot or not await self.list_registrations_for_end(session_id)

    async def stop_host(
        self, reg: HostRegistration, *, before_dispatch: far_side_client.StopDispatch | None = None,
        forward_custody: Callable[[dict[str, object] | None], Awaitable[None]] | None = None,
    ) -> bool:
        from .stop_forward_custody import known_stop_absence
        require_identity = before_dispatch is not None
        if not await self._settle_unclosed_tunnels(reg.session_id):
            raise TransportUnavailableError("pending-tunnel-cleanup")
        if require_identity:
            if reg.boot_id is None or reg.host_start_ticks is None:
                return False
            if (absent := await known_stop_absence(self, reg)) is not None:
                if absent:
                    self._secrets.pop((reg.session_id, reg.launch_id), None)
                return absent
        secret_hex = self._lookup_secret(reg.session_id, reg.launch_id)
        if secret_hex is not None and reg.host_start_ticks is not None and reg.boot_id is not None:
            from .mesh_profile import GeneratedForwardUnavailable
            from .stop_forward_custody import capture_stop_forward, capture_stop_forward_births

            caller_owned = require_identity and self._forward_factory is None
            if caller_owned and sys.platform != "linux":
                raise TransportUnavailableError("stop-forward-custody-unsupported")
            tunnel = None
            unavailable = False
            complete = False
            try:
                if caller_owned and forward_custody is not None:
                    async def store_gated_births(guardian: int, native: int, directory: dict[str, object]) -> None:
                        witness = capture_stop_forward_births(guardian, native, directory=directory)
                        await forward_custody(witness)
                        self._stop_forward_witnesses[reg.session_id] = witness

                    tunnel = await self._open_forward(reg, caller_owned=True, before_exec=store_gated_births)
                else:
                    if forward_custody is not None:
                        await forward_custody(None)
                    tunnel = await self._open_forward(reg, caller_owned=True) if caller_owned else await self._open_forward(reg)
                    if caller_owned:
                        self._stop_forward_witnesses[reg.session_id] = capture_stop_forward(tunnel)
                connect_host, connect_port = tunnel_dial(tunnel)
                complete = await _terminate_via_protocol(
                    connect_host,
                    connect_port,
                    reg,
                    secret_hex,
                    timeout=self._terminate_timeout_s,
                    before_dispatch=before_dispatch,
                )
            except GeneratedForwardUnavailable:
                unavailable = True
            except far_side_v2.FarSideError as exc:
                if exc.code != "unavailable":
                    return False
                unavailable = True
            finally:
                self._stop_forward_witnesses.pop(reg.session_id, None)
                closed = (
                    await self._close_or_retain(reg.session_id, tunnel)
                    if tunnel is not None else not self._unclosed_tunnels.get(reg.session_id)
                )
            if complete:
                self._secrets.pop((reg.session_id, reg.launch_id), None)
                return closed
            if unavailable and not require_identity:
                regs = await self.list_registrations(reg.session_id)
                if select_registration(
                    regs,
                    session_id=reg.session_id,
                    preferred_launch_id=reg.launch_id,
                ) is None:
                    self._secrets.pop((reg.session_id, reg.launch_id), None)
                    return closed
                return False
            return False

        if require_identity:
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

