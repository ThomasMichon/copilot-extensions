"""Workstation opt-in projection and self-healing loopback Gateway tunnel conduit.

Replaces host-local federation scripts on developer workstations and DevBoxes:

1. ``apply_workstation_opt_in`` projects all 5 canonical
   ``copilot-extensions.service-federation`` v1 envelopes into
   ``~/.copilot-extensions/federation/{vault,dispatch,pull-requests,chat,index}.json``,
   optionally writes ``~/.agent-vault/federated-relay.json`` and
   ``~/.agent-vault/runtime-profile.json`` when the workstation opts in as a
   credential custodian, and renders OS-native startup wrappers (systemd user
   unit on Linux/WSL, headless PowerShell + Task Scheduler registration script
   on Windows — never auto-registering scheduled tasks without explicit consent).
2. ``run_gateway_tunnel_conduit`` maintains a self-healing loopback SSH tunnel
   to the fleet controller's unified ``fleet-gateway`` and continuously writes
   bounded ``fleet-manager.gateway-conduit`` v2 heartbeats (``expires_at`` <=
   ``now + 9s``), transitioning cleanly to ``state: "stopped"`` on disconnect
   or shutdown.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .planning import PlanError, identifier, integer

WORKSTATION_OPT_IN_SCHEMA = "fleet-manager.workstation-opt-in"
WORKSTATION_OPT_IN_VERSION = 1
SERVICE_FEDERATION_SCHEMA = "copilot-extensions.service-federation"
SERVICE_FEDERATION_VERSION = 1
CONDUIT_SCHEMA = "fleet-manager.gateway-conduit"
CONDUIT_VERSION = 2
VAULT_RELAY_SCHEMA = "agent-vault.federated-relay"
VAULT_RELAY_VERSION = 1

DEFAULT_GATEWAY_ORIGIN = "https://fleet-gateway:8443"
DEFAULT_CONDUIT_TTL_SECONDS = 8.0
MAX_CONDUIT_TTL_SECONDS = 9.0
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 2.0

_SSH_TARGET_RE = re.compile(r"^[A-Za-z0-9._@-]{1,256}\Z")
_SLOT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
_PREFIX_RE = re.compile(r"^/[A-Za-z0-9._~/-]{1,255}\Z")
_WINDOWS_CREATE_NO_WINDOW = 0x08000000

DEFAULT_DOMAIN_PROFILES: tuple[tuple[str, str, str, str], ...] = (
    ("dispatch", "dispatch", "/api/v1/dispatch", "federated-central"),
    ("pull-requests", "pull-requests", "/api/v1/pull-requests", "federated-read-direct-write"),
    ("chat", "chat", "/api/v1/chat", "federated-central"),
    ("index", "index", "/api/v1/index", "federated-read"),
    ("vault", "vault", "/api/v1/vault", "federated-read"),
)

DEFAULT_UNAVAILABLE_POLICY: dict[str, str] = {
    "dispatch": "pause",
    "pull-requests": "pause",
    "chat": "pause",
    "index": "local-fallback",
    "vault": "fail",
}


def _validate_https_origin(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value.startswith("https://")
        or len(value) > 512
        or any(ord(ch) < 33 or ord(ch) > 126 for ch in value)
        or any(ch in value for ch in ("?", "#", "\\", "%"))
    ):
        raise PlanError("gateway origin must be a canonical https:// origin")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise PlanError("gateway origin has invalid port") from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
        or parsed.netloc != parsed.netloc.lower()
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise PlanError("gateway origin must be a canonical https:// origin without path")
    return value


def _validate_abs_path(value: str, label: str) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= 4096 or any(ord(c) < 32 for c in value):
        raise PlanError(f"{label} must be a bounded absolute path")
    is_posix_abs = value.startswith("/") and not value.startswith("//")
    is_native_abs = Path(value).is_absolute()
    if not (is_posix_abs or is_native_abs):
        raise PlanError(f"{label} must be an absolute path")
    if ".." in value.replace("\\", "/").split("/"):
        raise PlanError(f"{label} cannot contain parent traversal")
    return value


def _validate_ssh_target(value: str) -> str:
    if not isinstance(value, str) or not _SSH_TARGET_RE.fullmatch(value) or value.startswith("-"):
        raise PlanError("ssh_target must be a safe SSH host or user@host")
    return value


def _write_json_atomic(path: Path, payload: Mapping[str, Any], *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    encoded = json.dumps(dict(payload), indent=2, sort_keys=False).encode("utf-8") + b"\n"
    try:
        tmp.write_bytes(encoded)
        if hasattr(os, "chmod") and os.name != "nt":
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise PlanError(f"failed to write {path.name} atomically") from None


def _write_text_atomic(path: Path, content: str, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        if hasattr(os, "chmod") and os.name != "nt":
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise PlanError(f"failed to write {path.name} atomically") from None


@dataclass(frozen=True)
class WorkstationOptInSpec:
    """Declarative workstation/DevBox federation opt-in parameters."""

    fleet: str
    gateway: str
    ssh_target: str
    federation_dir: Path
    conduit_file: str
    ca_file: str
    client_proof_key_file: str
    client_principal: str = "fleet-client"
    gateway_origin: str = DEFAULT_GATEWAY_ORIGIN
    local_port: int = 8443
    remote_port: int = 8443
    vault_custodian: bool = False
    vault_home_dir: Path | None = None
    vault_principal: str | None = None
    vault_slot: str = "vault"
    vault_installation: str | None = None
    vault_proof_key_file: str | None = None
    vault_account_policy_file: str | None = None
    vault_grants: tuple[dict[str, Any], ...] = ()
    slot_overrides: Mapping[str, str] | None = None
    fleet_manager_bin: str = "fleet-manager"
    windows_scheduled_task: bool = False


def build_service_federation_envelopes(spec: WorkstationOptInSpec) -> dict[str, dict[str, Any]]:
    """Build all 5 canonical ``copilot-extensions.service-federation`` v1 documents."""
    identifier(spec.fleet, "fleet")
    identifier(spec.gateway, "gateway")
    _validate_ssh_target(spec.ssh_target)
    origin = _validate_https_origin(spec.gateway_origin)
    conduit_file = _validate_abs_path(spec.conduit_file, "conduit_file")
    ca_file = _validate_abs_path(spec.ca_file, "ca_file")
    client_key = _validate_abs_path(spec.client_proof_key_file, "client_proof_key_file")
    identifier(spec.client_principal, "client_principal")
    integer(spec.local_port, "local_port", minimum=1024, maximum=65535)
    integer(spec.remote_port, "remote_port", minimum=1024, maximum=65535)

    overrides = dict(spec.slot_overrides or {})
    envelopes: dict[str, dict[str, Any]] = {}
    for domain, default_slot, prefix, default_mode in DEFAULT_DOMAIN_PROFILES:
        slot = overrides.get(domain, default_slot)
        if not _SLOT_RE.fullmatch(slot):
            raise PlanError(f"invalid gateway slot for domain {domain}")
        if not _PREFIX_RE.fullmatch(prefix):
            raise PlanError(f"invalid gateway prefix for domain {domain}")
        mode = default_mode
        principal = spec.client_principal
        proof_key = client_key
        if domain == "vault" and spec.vault_custodian:
            mode = "credential-custodian"
            if not spec.vault_principal or not spec.vault_proof_key_file:
                raise PlanError(
                    "vault_custodian opt-in requires vault_principal and vault_proof_key_file"
                )
            identifier(spec.vault_principal, "vault_principal")
            principal = spec.vault_principal
            proof_key = _validate_abs_path(spec.vault_proof_key_file, "vault_proof_key_file")
            slot = overrides.get("vault", spec.vault_slot)
            if not _SLOT_RE.fullmatch(slot):
                raise PlanError("invalid vault_slot")

        envelopes[domain] = {
            "schema": SERVICE_FEDERATION_SCHEMA,
            "version": SERVICE_FEDERATION_VERSION,
            "domain": domain,
            "mode": mode,
            "gateway": {
                "origin": origin,
                "conduit_file": conduit_file,
                "ca_file": ca_file,
                "slot": slot,
                "path_prefix": prefix,
            },
            "auth": {
                "kind": "machine-proof",
                "principal": principal,
                "audience": origin,
                "resource": slot,
                "proof_key_file": proof_key,
            },
            "on_unavailable": DEFAULT_UNAVAILABLE_POLICY[domain],
        }
    return envelopes


def build_vault_federated_relay_config(spec: WorkstationOptInSpec) -> dict[str, Any]:
    """Build canonical ``agent-vault.federated-relay`` v1 configuration for custodian mode."""
    if not spec.vault_custodian:
        raise PlanError("vault relay configuration requires vault_custodian=True")
    if (
        not spec.vault_principal
        or not spec.vault_installation
        or not spec.vault_proof_key_file
        or not spec.vault_account_policy_file
    ):
        raise PlanError(
            "vault_custodian requires vault_principal, vault_installation, "
            "vault_proof_key_file, and vault_account_policy_file"
        )
    identifier(spec.fleet, "fleet")
    identifier(spec.gateway, "gateway")
    identifier(spec.vault_principal, "vault_principal")
    identifier(spec.vault_installation, "vault_installation")
    origin = _validate_https_origin(spec.gateway_origin)
    slot = (spec.slot_overrides or {}).get("vault", spec.vault_slot)
    if not _SLOT_RE.fullmatch(slot):
        raise PlanError("invalid vault slot")
    if not (1 <= len(spec.vault_grants) <= 128):
        raise PlanError("vault_custodian requires 1..128 validated grants")
    base_fields = {"principal", "source", "account", "recipient", "host", "action"}
    validated_grants: list[dict[str, Any]] = []
    for grant in spec.vault_grants:
        if not isinstance(grant, dict):
            raise PlanError("vault grant must be a JSON object")
        action = grant.get("action")
        if action == "get-github-token":
            expected_keys = base_fields
        elif action == "get-azure-token":
            expected_keys = base_fields | {"resource", "tenant"}
        else:
            raise PlanError("vault grant action must be get-github-token or get-azure-token")
        if set(grant) != expected_keys:
            raise PlanError("vault grant fields do not match required schema")
        for key, val in grant.items():
            if (
                not isinstance(val, str)
                or not 0 < len(val) <= 2048
                or any(ord(ch) < 33 or ord(ch) > 126 for ch in val)
                or val == "*"
            ):
                raise PlanError(f"invalid vault grant field {key}")
        validated_grants.append(dict(grant))
    return {
        "schema": VAULT_RELAY_SCHEMA,
        "version": VAULT_RELAY_VERSION,
        "mode": "federated-relay",
        "fleet": spec.fleet,
        "gateway": spec.gateway,
        "slot": slot,
        "installation": spec.vault_installation,
        "service": "vault",
        "prefix": "/api/v1/vault",
        "gateway_origin": origin,
        "conduit_file": _validate_abs_path(spec.conduit_file, "conduit_file"),
        "gateway_ca": _validate_abs_path(spec.ca_file, "ca_file"),
        "proof_key_file": _validate_abs_path(spec.vault_proof_key_file, "vault_proof_key_file"),
        "account_policy_file": _validate_abs_path(
            spec.vault_account_policy_file, "vault_account_policy_file"
        ),
        "grants": validated_grants,
        "auth": {
            "kind": "machine",
            "principal": spec.vault_principal,
            "audience": origin,
        },
    }


def _systemd_escape_arg(token: str) -> str:
    escaped = (
        token.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("%", "%%")
        .replace("$", "$$")
    )
    return f'"{escaped}"'


def _ps_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def render_workstation_conduit_launchers(spec: WorkstationOptInSpec) -> dict[str, str]:
    """Render OS-native background launchers for ``fleet-manager gateway-tunnel-conduit``."""
    import shutil

    _validate_ssh_target(spec.ssh_target)
    origin = _validate_https_origin(spec.gateway_origin)
    conduit = _validate_abs_path(spec.conduit_file, "conduit_file")
    ca_path = _validate_abs_path(spec.ca_file, "ca_file")
    integer(spec.local_port, "local_port", minimum=1024, maximum=65535)
    integer(spec.remote_port, "remote_port", minimum=1024, maximum=65535)
    if any(ch in spec.fleet_manager_bin for ch in "\r\n;'\"`|$&<>"):
        raise PlanError("fleet_manager_bin contains unsupported characters")
    fm_bin = spec.fleet_manager_bin
    if not (fm_bin.startswith("/") or Path(fm_bin).is_absolute()):
        resolved = shutil.which(fm_bin)
        if resolved:
            fm_bin = resolved

    exec_parts = [
        fm_bin,
        "gateway-tunnel-conduit",
        "--ssh-target",
        spec.ssh_target,
        "--gateway-origin",
        origin,
        "--conduit-file",
        conduit,
        "--ca-file",
        ca_path,
        "--local-port",
        str(spec.local_port),
        "--remote-port",
        str(spec.remote_port),
    ]
    systemd_unit = "\n".join(
        [
            "# Managed by fleet-manager workstation-opt-in; do not edit by hand.",
            "[Unit]",
            f"Description=Self-healing loopback SSH conduit to Fleet Gateway ({spec.fleet})",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "ExecStart=" + " ".join(_systemd_escape_arg(part) for part in exec_parts),
            "Restart=always",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )

    ps_script = "\n".join(
        [
            "# Managed by fleet-manager workstation-opt-in; headless logon launcher.",
            "$ErrorActionPreference = 'Stop'",
            f"$fm = {_ps_single_quote(fm_bin)}",
            "$argsList = @(",
            "  'gateway-tunnel-conduit',",
            f"  '--ssh-target', {_ps_single_quote(spec.ssh_target)},",
            f"  '--gateway-origin', {_ps_single_quote(origin)},",
            f"  '--conduit-file', {_ps_single_quote(conduit)},",
            f"  '--ca-file', {_ps_single_quote(ca_path)},",
            f"  '--local-port', '{spec.local_port}',",
            f"  '--remote-port', '{spec.remote_port}'",
            ")",
            "& $fm @argsList",
            "",
        ]
    )
    rendered = {
        "fleet-gateway-conduit.service": systemd_unit,
        "start-fleet-gateway-conduit.ps1": ps_script,
    }
    if spec.windows_scheduled_task:
        task_name = f"FleetGatewayConduit-{spec.fleet}"
        rendered["register-fleet-gateway-conduit-task.ps1"] = "\n".join(
            [
                "# Managed by fleet-manager workstation-opt-in; run explicitly to register logon task.",
                "$ErrorActionPreference = 'Stop'",
                "$scriptPath = Join-Path $PSScriptRoot 'start-fleet-gateway-conduit.ps1'",
                "$action = New-ScheduledTaskAction -Execute 'pwsh.exe' -Argument \"-NoProfile -WindowStyle Hidden -File `\"$scriptPath`\"\"",
                "$trigger = New-ScheduledTaskTrigger -AtLogOn",
                "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries",
                f"Register-ScheduledTask -TaskName {_ps_single_quote(task_name)} -Action $action -Trigger $trigger -Settings $settings -Force",
                "",
            ]
        )
    return rendered


def apply_workstation_opt_in(
    spec: WorkstationOptInSpec,
    *,
    launcher_dir: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Build and validate all requested artifacts before performing any file writes."""
    # Phase 1: Pure validation & artifact construction (no writes on any validation error).
    envelopes = build_service_federation_envelopes(spec)
    relay_doc: dict[str, Any] | None = None
    profile_doc: dict[str, Any] | None = None
    if spec.vault_custodian:
        if spec.vault_home_dir is None:
            raise PlanError("vault_custodian opt-in requires --vault-home-dir")
        relay_doc = build_vault_federated_relay_config(spec)
        profile_doc = {
            "schema": "agent-vault.runtime-profile",
            "version": 1,
            "profile": "federated-relay",
        }
    launchers = render_workstation_conduit_launchers(spec)

    # Phase 2: Publish validated artifacts.
    written_envelopes: dict[str, str] = {}
    for domain, doc in sorted(envelopes.items()):
        target = spec.federation_dir / f"{domain}.json"
        if not dry_run:
            _write_json_atomic(target, doc, mode=0o600)
        written_envelopes[domain] = str(target)

    vault_files: dict[str, str] = {}
    if spec.vault_custodian and relay_doc is not None and profile_doc is not None:
        assert spec.vault_home_dir is not None
        relay_path = spec.vault_home_dir / "federated-relay.json"
        profile_path = spec.vault_home_dir / "runtime-profile.json"
        if not dry_run:
            _write_json_atomic(relay_path, relay_doc, mode=0o600)
            _write_json_atomic(profile_path, profile_doc, mode=0o600)
        vault_files["federated_relay"] = str(relay_path)
        vault_files["runtime_profile"] = str(profile_path)

    written_launchers: dict[str, str] = {}
    if launcher_dir is not None:
        for name, content in sorted(launchers.items()):
            target = launcher_dir / name
            if not dry_run:
                _write_text_atomic(target, content, mode=0o600)
            written_launchers[name] = str(target)

    return {
        "schema": WORKSTATION_OPT_IN_SCHEMA,
        "version": WORKSTATION_OPT_IN_VERSION,
        "fleet": spec.fleet,
        "gateway": spec.gateway,
        "gateway_origin": spec.gateway_origin,
        "vault_custodian": spec.vault_custodian,
        "dry_run": dry_run,
        "federation_envelopes": written_envelopes,
        "vault_files": vault_files,
        "launchers": written_launchers if written_launchers else launchers,
    }


def build_conduit_document(
    *,
    gateway_origin: str,
    connect_host: str,
    connect_port: int,
    generation: str,
    state: str,
    expires_at: float,
) -> dict[str, Any]:
    """Construct a canonical ``fleet-manager.gateway-conduit`` v2 document."""
    origin = _validate_https_origin(gateway_origin)
    if connect_host not in ("127.0.0.1", "::1"):
        raise PlanError("conduit connect_host must be loopback (127.0.0.1 or ::1)")
    integer(connect_port, "connect_port", minimum=1, maximum=65535)
    if state not in ("ready", "stopped"):
        raise PlanError("conduit state must be ready or stopped")
    return {
        "schema": CONDUIT_SCHEMA,
        "version": CONDUIT_VERSION,
        "gateway_origin": origin,
        "connect_host": connect_host,
        "connect_port": connect_port,
        "generation": generation,
        "state": state,
        "expires_at": round(float(expires_at), 3),
    }


@contextmanager
def _conduit_owner_lease(conduit_file: Path) -> Iterator[None]:
    """Acquire an OS-enforced exclusive per-conduit lease so a second instance never clobbers heartbeats."""
    lock_path = conduit_file.with_name(f".{conduit_file.name}.conduit.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                raise PlanError(
                    "gateway conduit lease is already held by another live instance"
                ) from None
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                raise PlanError(
                    "gateway conduit lease is already held by another live instance"
                ) from None
        yield
    finally:
        if acquired:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


class _LoopbackChallengeHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        sni_host: str,
        sni_port: int,
        *,
        connect_host: str,
        connect_port: int,
        context: ssl.SSLContext,
        timeout: float,
    ) -> None:
        super().__init__(sni_host, sni_port, timeout=timeout, context=context)
        self._connect_host = connect_host
        self._connect_port = connect_port
        self._tls_context = context

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._connect_host, self._connect_port), self.timeout)
        try:
            self.sock = self._tls_context.wrap_socket(raw_sock, server_hostname=self.host)
        except BaseException:
            raw_sock.close()
            raise


class _GatewayChallengeProber:
    """Reusable TLS/HTTPS prober caching SSLContext and invalidating on CA file change."""

    def __init__(self, gateway_origin: str, *, ca_file: Path | None = None, timeout: float = 2.0) -> None:
        self._origin = gateway_origin
        self._ca_file = ca_file
        self._timeout = timeout
        self._cached_sig: tuple[int, int] | None = None
        self._cached_context: ssl.SSLContext | None = None

    def _tls_context(self) -> ssl.SSLContext:
        sig: tuple[int, int] | None = None
        if self._ca_file is not None:
            st = self._ca_file.stat()
            sig = (st.st_mtime_ns, st.st_size)
        if self._cached_context is None or sig != self._cached_sig:
            ctx = ssl.create_default_context(
                cafile=str(self._ca_file) if self._ca_file is not None else None
            )
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            self._cached_context = ctx
            self._cached_sig = sig
        return self._cached_context

    def __call__(self, local_host: str, local_port: int) -> bool:
        parsed = urlsplit(self._origin)
        if not parsed.hostname:
            return False
        try:
            context = self._tls_context()
        except (OSError, ssl.SSLError):
            return False
        conn = _LoopbackChallengeHTTPSConnection(
            parsed.hostname,
            parsed.port if parsed.port is not None else 443,
            connect_host=local_host,
            connect_port=local_port,
            context=context,
            timeout=self._timeout,
        )
        try:
            conn.request("GET", "/_fleet/machine-challenge", headers={"Host": parsed.netloc})
            resp = conn.getresponse()
            _ = resp.read(4096)
            return resp.status == 200
        except (OSError, http.client.HTTPException, ssl.SSLError):
            return False
        finally:
            conn.close()


def _format_local_forward_spec(local_host: str, local_port: int, remote_port: int) -> str:
    bind_host = f"[{local_host}]" if ":" in local_host else local_host
    return f"{bind_host}:{local_port}:127.0.0.1:{remote_port}"


def _spawn_ssh_tunnel(
    *,
    ssh_binary: str,
    ssh_target: str,
    local_host: str,
    local_port: int,
    remote_port: int,
    ssh_identity_file: str | None = None,
) -> subprocess.Popen[bytes]:
    argv = [
        ssh_binary,
        "-N",
        "-o",
        "BatchMode=yes",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
    ]
    if ssh_identity_file is not None:
        argv.extend(["-i", _validate_abs_path(ssh_identity_file, "ssh_identity_file")])
    argv.extend(
        [
            "-L",
            _format_local_forward_spec(local_host, local_port, remote_port),
            _validate_ssh_target(ssh_target),
        ]
    )
    creationflags = _WINDOWS_CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )


def _admit_and_run_conduit(
    run_loop: Callable[[], dict[str, Any]],
    *,
    runtime_root: str | os.PathLike[str] | None = None,
    registry_root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Shared daemon-instance admission entrypoint for the loopback Gateway conduit."""
    try:
        from agent_procutil.daemon_instances import admit_daemon_instance
    except ImportError:
        raise PlanError("gateway-tunnel-conduit requires the service-gateway extra") from None
    with admit_daemon_instance(
        "fleet-manager-gateway-conduit",
        source=__file__,
        purpose="production",
        runtime_root=runtime_root,
        registry_root=registry_root,
    ):
        return run_loop()


def run_gateway_tunnel_conduit(
    *,
    ssh_target: str,
    gateway_origin: str,
    conduit_file: Path,
    local_port: int = 8443,
    remote_port: int = 8443,
    local_host: str = "127.0.0.1",
    ssh_binary: str = "ssh",
    ssh_identity_file: str | None = None,
    ca_file: Path | None = None,
    ttl_seconds: float = DEFAULT_CONDUIT_TTL_SECONDS,
    interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    max_iterations: int | None = None,
    runtime_root: str | os.PathLike[str] | None = None,
    registry_root: str | os.PathLike[str] | None = None,
    probe_fn: Callable[[str, int], bool] | None = None,
    spawn_fn: Callable[[], Any] | None = None,
    now_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Supervise the loopback SSH Gateway tunnel and refresh ``gateway-conduit.json`` v2."""
    _validate_ssh_target(ssh_target)
    origin = _validate_https_origin(gateway_origin)
    if local_host not in ("127.0.0.1", "::1"):
        raise PlanError("local_host must be loopback (127.0.0.1 or ::1)")
    integer(local_port, "local_port", minimum=1024, maximum=65535)
    integer(remote_port, "remote_port", minimum=1024, maximum=65535)
    if not (1.0 <= ttl_seconds <= MAX_CONDUIT_TTL_SECONDS):
        raise PlanError("ttl_seconds must be within 1.0..9.0 seconds")
    if not (0.1 <= interval_seconds < ttl_seconds):
        raise PlanError("interval_seconds must be positive and less than ttl_seconds")

    probe: Callable[[str, int], bool] = (
        _GatewayChallengeProber(origin, ca_file=ca_file) if probe_fn is None else probe_fn
    )
    stop_requested = False

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    if max_iterations is None:
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, _on_signal)
                except ValueError:
                    pass

    def _loop() -> dict[str, Any]:
        with _conduit_owner_lease(conduit_file):
            proc: Any = None
            generation = f"gen-{secrets.token_hex(8)}"
            heartbeats = 0
            restarts = 0
            iterations = 0

            def _now() -> float:
                return time.time() if now_fn is None else float(now_fn())

            def _write_state(state: str) -> None:
                doc = build_conduit_document(
                    gateway_origin=origin,
                    connect_host=local_host,
                    connect_port=local_port,
                    generation=generation,
                    state=state,
                    expires_at=_now() + (ttl_seconds if state == "ready" else 0.0),
                )
                _write_json_atomic(conduit_file, doc, mode=0o600)

            try:
                while not stop_requested:
                    if max_iterations is not None and iterations >= max_iterations:
                        break
                    iterations += 1
                    if proc is None or proc.poll() is not None:
                        if proc is not None:
                            restarts += 1
                            generation = f"gen-{secrets.token_hex(8)}"
                        proc = (
                            spawn_fn()
                            if spawn_fn is not None
                            else _spawn_ssh_tunnel(
                                ssh_binary=ssh_binary,
                                ssh_target=ssh_target,
                                local_host=local_host,
                                local_port=local_port,
                                remote_port=remote_port,
                                ssh_identity_file=ssh_identity_file,
                            )
                        )
                    if proc.poll() is None and probe(local_host, local_port):
                        _write_state("ready")
                        heartbeats += 1
                    else:
                        _write_state("stopped")
                    if max_iterations is not None and iterations >= max_iterations:
                        break
                    sleep_fn(interval_seconds)
            finally:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except (subprocess.TimeoutExpired, OSError):
                        proc.kill()
                _write_state("stopped")

            return {
                "schema": "fleet-manager.gateway-tunnel-conduit-summary",
                "version": 1,
                "gateway_origin": origin,
                "conduit_file": str(conduit_file),
                "heartbeats": heartbeats,
                "restarts": restarts,
                "final_state": "stopped",
            }

    return _admit_and_run_conduit(
        _loop, runtime_root=runtime_root, registry_root=registry_root
    )
