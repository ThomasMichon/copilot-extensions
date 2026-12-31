"""Multi-node worker Komodo Periphery unit renderer and Komodo Core server enrollment.

Turns manual worker CDE onboarding (restricted SSH loopback tunnel to the
controller's Komodo Core, rootless ``komodo-periphery.container`` Quadlet,
controller ``authorized_keys`` restriction entry, and Komodo Core 2.3.4
``CreateServer`` + ``UpdateServerPublicKey`` + ``GetServerState`` check) into
deterministic, fail-closed native ``fleet-manager`` operations.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .bootstrap_quadlets import (
    _assert_no_plaintext_secret_env,
    _shared_selinux_label,
    _validate_abs_posix,
    _validate_image,
    _vol,
)
from .planning import MAX_BYTES, PlanError, identifier, integer
from .podman_verifier import verify_rootless_podman_socket

WORKER_PERIPHERY_SCHEMA = "fleet-manager.worker-periphery-units.v1"
DEFAULT_KOMODO_CORE_PORT = 9120
DEFAULT_ADMIN_USERNAME_SECRET = "fleet-komodo-admin-username"
DEFAULT_ADMIN_PASSWORD_SECRET = "fleet-komodo-admin-password"

_POSIX_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}\Z")
_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}\Z")
_SSH_PUBKEY_RE = re.compile(
    r"^(?:ssh-ed25519|ecdsa-sha2-nistp256|ecdsa-sha2-nistp384|ecdsa-sha2-nistp521|ssh-rsa)"
    r" [A-Za-z0-9+/=]{32,4096}(?: [A-Za-z0-9._@+-]{1,128})?\Z"
)
_SECRET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}\Z")

HttpPostFn = Callable[[str, Mapping[str, Any], str | None], Any]
SecretReaderFn = Callable[[str], str]


@dataclass(frozen=True)
class WorkerPeripherySpec:
    """Declarative specification for one worker node's Komodo Periphery + SSH tunnel."""

    server_name: str
    controller_host: str
    controller_ssh_user: str
    service_user: str
    service_uid: int
    service_gid: int
    linger_enabled: bool
    state_root: str
    periphery_image: str
    periphery_env_file: str
    ssh_identity_file: str
    ssh_known_hosts_file: str
    ssh_public_key: str | None = None
    podman_socket: str | None = None
    local_core_port: int = DEFAULT_KOMODO_CORE_PORT
    remote_core_port: int = DEFAULT_KOMODO_CORE_PORT
    selinux_label: str = "none"
    ssh_binary: str = "/usr/bin/ssh"

    @property
    def effective_podman_socket(self) -> str:
        if self.podman_socket is not None:
            return self.podman_socket
        return f"/run/user/{self.service_uid}/podman/podman.sock"

    @property
    def linger_command(self) -> str:
        return f"loginctl enable-linger {self.service_user}"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so Komodo admin credentials and JWTs never leave the endpoint."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise PlanError(f"refused HTTP redirect ({code}) on authenticated Komodo request")


def _validate_systemd_ssh_path(path: str, label: str) -> str:
    checked = _validate_abs_posix(path, label)
    if any(ch.isspace() or ch in "\"'\\;`$|&<>()[]{}" for ch in checked):
        raise PlanError(f"{label} contains characters unsafe for systemd/SSH ExecStart")
    return checked


def _validate_ssh_public_key(key_line: str) -> str:
    stripped = key_line.strip()
    if not _SSH_PUBKEY_RE.fullmatch(stripped) or "\n" in stripped or "\r" in stripped:
        raise PlanError("ssh_public_key must be a single clean OpenSSH public key line")
    return stripped


def render_authorized_keys_entry(ssh_public_key: str, *, remote_core_port: int) -> str:
    """Render a valid OpenSSH tunnel-only ``authorized_keys`` entry.

    Pair with controller ``sshd_config`` ``AllowTcpForwarding local`` (rendered
    as ``controller-sshd-local-forward.conf``) to forbid remote ``-R`` listeners.
    """
    integer(remote_core_port, "remote_core_port", minimum=1024, maximum=65535)
    clean_key = _validate_ssh_public_key(ssh_public_key)
    return (
        f'restrict,port-forwarding,permitopen="127.0.0.1:{remote_core_port}",'
        f'command="/bin/false" {clean_key}\n'
    )


def render_controller_sshd_local_forward_policy(controller_ssh_user: str) -> str:
    """Render a scoped controller ``sshd_config.d`` snippet permitting local forwarding only."""
    if not isinstance(controller_ssh_user, str) or not _POSIX_USER_RE.fullmatch(
        controller_ssh_user
    ):
        raise PlanError("controller_ssh_user must be a valid POSIX username")
    return "\n".join(
        [
            "# Managed by fleet-manager render-worker-periphery; install in /etc/ssh/sshd_config.d/",
            f"Match User {controller_ssh_user}",
            "    AllowTcpForwarding local",
            "",
        ]
    )


def verify_worker_periphery_spec(spec: WorkerPeripherySpec) -> None:
    """Validate all rootless, linger, socket, image, and SSH hygiene preconditions."""
    if type(spec) is not WorkerPeripherySpec:
        raise PlanError("WorkerPeripherySpec instance required")
    identifier(spec.server_name, "worker server_name")
    if not isinstance(spec.controller_host, str) or not _SSH_HOST_RE.fullmatch(
        spec.controller_host
    ):
        raise PlanError("controller_host must be a valid hostname or IP address")
    if not isinstance(spec.controller_ssh_user, str) or not _POSIX_USER_RE.fullmatch(
        spec.controller_ssh_user
    ):
        raise PlanError("controller_ssh_user must be a valid POSIX username")
    if (
        not isinstance(spec.service_user, str)
        or not _POSIX_USER_RE.fullmatch(spec.service_user)
        or spec.service_user == "root"
    ):
        raise PlanError("worker service_user must be a valid non-root POSIX user")
    integer(spec.service_uid, "worker service_uid", minimum=1000, maximum=65533)
    integer(spec.service_gid, "worker service_gid", minimum=1000, maximum=65533)
    if type(spec.linger_enabled) is not bool or not spec.linger_enabled:
        raise PlanError(
            "worker Periphery requires rootless systemd linger precondition "
            f"({spec.linger_command})"
        )
    integer(spec.local_core_port, "local_core_port", minimum=1024, maximum=65535)
    integer(spec.remote_core_port, "remote_core_port", minimum=1024, maximum=65535)
    if spec.selinux_label not in ("Z", "z", "none"):
        raise PlanError("worker selinux_label must be 'Z', 'z', or 'none'")

    socket_path = verify_rootless_podman_socket(spec.effective_podman_socket)
    if not socket_path.startswith(f"/run/user/{spec.service_uid}/"):
        raise PlanError("worker podman_socket UID must match service_uid")

    _validate_systemd_ssh_path(spec.state_root, "worker state_root")
    _validate_systemd_ssh_path(spec.periphery_env_file, "worker periphery_env_file")
    _validate_systemd_ssh_path(spec.ssh_identity_file, "worker ssh_identity_file")
    _validate_systemd_ssh_path(spec.ssh_known_hosts_file, "worker ssh_known_hosts_file")
    _validate_systemd_ssh_path(spec.ssh_binary, "worker ssh_binary")
    _validate_image(spec.periphery_image, "worker periphery_image")
    if spec.ssh_public_key is not None:
        _validate_ssh_public_key(spec.ssh_public_key)


def render_worker_periphery_units(spec: WorkerPeripherySpec) -> dict[str, str]:
    """Deterministically render worker tunnel service, Periphery Quadlet, and optional auth line."""
    verify_worker_periphery_spec(spec)
    keys_dir = f"{spec.state_root}/komodo/keys"
    periphery_root = f"{spec.state_root}/komodo/periphery"
    socket_path = spec.effective_podman_socket

    tunnel_unit = "\n".join(
        [
            "# Managed by fleet-manager render-worker-periphery; do not edit by hand.",
            "[Unit]",
            (
                f"Description=Restricted loopback SSH tunnel to {spec.controller_host} "
                f"Komodo Core (127.0.0.1:{spec.remote_core_port})"
            ),
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            (
                f"ExecStart={spec.ssh_binary} -N -o BatchMode=yes -o ExitOnForwardFailure=yes "
                "-o ServerAliveInterval=30 -o ServerAliveCountMax=3 "
                f"-o UserKnownHostsFile={spec.ssh_known_hosts_file} "
                f"-i {spec.ssh_identity_file} "
                f"-L 127.0.0.1:{spec.local_core_port}:127.0.0.1:{spec.remote_core_port} "
                f"{spec.controller_ssh_user}@{spec.controller_host}"
            ),
            "Restart=always",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )

    periphery_unit = "\n".join(
        [
            "# Managed by fleet-manager render-worker-periphery; do not edit by hand.",
            f"# Precondition: {spec.linger_command}",
            "[Unit]",
            f"Description=Komodo Periphery rootless Podman service ({spec.server_name})",
            "After=network-online.target podman.socket komodo-core-tunnel.service",
            "Requires=podman.socket komodo-core-tunnel.service",
            "",
            "[Container]",
            f"Image={spec.periphery_image}",
            "ContainerName=komodo-periphery",
            f"User={spec.service_uid}:{spec.service_gid}",
            f"UserNS=keep-id:uid={spec.service_uid},gid={spec.service_gid}",
            "Network=host",
            f"EnvironmentFile={spec.periphery_env_file}",
            "Environment=PERIPHERY_PRIVATE_KEY=file:/config/keys/periphery.key",
            f"Environment=PERIPHERY_CORE_ADDRESS=ws://127.0.0.1:{spec.local_core_port}",
            f"Environment=PERIPHERY_CONNECT_AS={spec.server_name}",
            "Environment=PERIPHERY_CORE_PUBLIC_KEYS=file:/config/keys/core.pub",
            f"Environment=PERIPHERY_ROOT_DIRECTORY={periphery_root}",
            "Environment=PERIPHERY_DISABLE_TERMINALS=true",
            "Environment=PERIPHERY_DISABLE_CONTAINER_TERMINALS=true",
            _vol(keys_dir, "/config/keys", selinux_label=_shared_selinux_label(spec.selinux_label)),
            _vol(periphery_root, periphery_root, selinux_label=spec.selinux_label),
            _vol(socket_path, "/var/run/docker.sock", selinux_label="none"),
            "SecurityLabelDisable=true",
            "NoNewPrivileges=true",
            "Label=komodo.skip=true",
            "Label=io.fleet-manager.ring=bootstrap",
            "Label=io.fleet-manager.role=komodo-periphery",
            "",
            "[Service]",
            "Restart=always",
            "RestartSec=5",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )
    _assert_no_plaintext_secret_env("komodo-periphery.container", periphery_unit)

    result = {
        "komodo-core-tunnel.service": tunnel_unit,
        "komodo-periphery.container": periphery_unit,
    }
    if spec.ssh_public_key is not None:
        result["controller-authorized-keys.line"] = render_authorized_keys_entry(
            spec.ssh_public_key, remote_core_port=spec.remote_core_port
        )
        result["controller-sshd-local-forward.conf"] = (
            render_controller_sshd_local_forward_policy(spec.controller_ssh_user)
        )
    return result


def write_worker_periphery_units(
    spec: WorkerPeripherySpec,
    *,
    systemd_user_dir: Path,
    quadlet_dir: Path,
) -> dict[str, Any]:
    """Render and atomically write worker tunnel unit + Periphery Quadlet."""
    units = render_worker_periphery_units(spec)
    systemd_user_dir.mkdir(parents=True, exist_ok=True)
    quadlet_dir.mkdir(parents=True, exist_ok=True)

    tunnel_path = systemd_user_dir / "komodo-core-tunnel.service"
    quadlet_path = quadlet_dir / "komodo-periphery.container"
    for target, content in (
        (tunnel_path, units["komodo-core-tunnel.service"]),
        (quadlet_path, units["komodo-periphery.container"]),
    ):
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(content, encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            tmp.unlink(missing_ok=True)
            raise PlanError(f"failed to write {target.name}") from None

    summary: dict[str, Any] = {
        "schema": WORKER_PERIPHERY_SCHEMA,
        "version": 1,
        "server_name": spec.server_name,
        "files": {
            "tunnel_service": str(tunnel_path),
            "periphery_quadlet": str(quadlet_path),
        },
    }
    if "controller-authorized-keys.line" in units:
        summary["controller_authorized_keys_line"] = units[
            "controller-authorized-keys.line"
        ].rstrip("\n")
    return summary


def _validate_komodo_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 512:
        raise PlanError("komodo_url must be a bounded URL")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise PlanError("komodo_url must be an http:// or https:// URL")
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise PlanError("plaintext http:// komodo_url is permitted only on loopback")
    return url.rstrip("/")


def _read_podman_secret(name: str) -> str:
    if not _SECRET_NAME_RE.fullmatch(name):
        raise PlanError("invalid Podman secret name")
    try:
        raw = subprocess.check_output(
            ["podman", "secret", "inspect", "--showsecret", name],
            stderr=subprocess.DEVNULL,
            timeout=15.0,
        )
        entries = json.loads(raw.decode("utf-8"))
        secret = entries[0]["SecretData"]
        if not isinstance(secret, str) or not secret.strip():
            raise ValueError
        return secret.strip()
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError):
        raise PlanError(f"failed to read Podman secret {name}") from None


def _default_komodo_post(
    base_url: str,
    path: str,
    body: Mapping[str, Any],
    jwt: str | None,
    *,
    timeout: float = 30.0,
) -> Any:
    headers = {"Content-Type": "application/json"}
    if jwt is not None:
        headers["Authorization"] = jwt
    request = urllib.request.Request(
        f"{base_url}{path}",
        data=json.dumps(dict(body), separators=(",", ":")).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise PlanError("Komodo API response exceeded byte limit")
            return json.loads(raw.decode("utf-8"))
    except PlanError:
        raise
    except urllib.error.HTTPError as exc:
        raise PlanError(f"Komodo API {path} failed with HTTP {exc.code}") from None
    except (OSError, urllib.error.URLError, UnicodeError, json.JSONDecodeError):
        raise PlanError(f"Komodo API {path} request failed") from None


def normalize_periphery_public_key(value: str) -> str:
    """Parse and normalize a Komodo 2.3.4 X25519 SPKI public key (PEM or base64 DER)."""
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
        from cryptography.hazmat.primitives.serialization import load_der_public_key

        from .komodo_identity import public_identity
    except ImportError as exc:
        raise PlanError("enroll-komodo-server requires the cryptography package") from exc
    der = public_identity(value)
    key = load_der_public_key(der)
    if not isinstance(key, X25519PublicKey):
        raise PlanError("Komodo Periphery public key must be an X25519 SPKI key")
    return base64.b64encode(der).decode("ascii")


def enroll_komodo_server(
    *,
    komodo_url: str,
    server_name: str,
    periphery_public_key: str,
    region: str | None = None,
    admin_username: str | None = None,
    admin_password: str | None = None,
    admin_username_secret: str = DEFAULT_ADMIN_USERNAME_SECRET,
    admin_password_secret: str = DEFAULT_ADMIN_PASSWORD_SECRET,
    wait_ok: bool = True,
    max_polls: int = 30,
    poll_interval_seconds: float = 1.0,
    dry_run: bool = False,
    http_post: HttpPostFn | None = None,
    secret_reader: SecretReaderFn | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Idempotently create a Komodo Core server, bind its Periphery public key, and verify Ok."""
    base_url = _validate_komodo_url(komodo_url)
    identifier(server_name, "server_name")
    clean_pubkey = normalize_periphery_public_key(periphery_public_key)
    if region is not None:
        identifier(region, "region")
    if wait_ok:
        integer(max_polls, "max_polls", minimum=1, maximum=3600)

    reader = _read_podman_secret if secret_reader is None else secret_reader
    username = admin_username if admin_username is not None else reader(admin_username_secret)
    password = admin_password if admin_password is not None else reader(admin_password_secret)

    def _post(path: str, payload: Mapping[str, Any], jwt: str | None = None) -> Any:
        if http_post is not None:
            return http_post(path, dict(payload), jwt)
        return _default_komodo_post(base_url, path, payload, jwt)

    login_doc = _post("/auth/login/LoginLocalUser", {"username": username, "password": password})
    jwt = (
        login_doc.get("data", {}).get("jwt")
        if isinstance(login_doc, dict) and isinstance(login_doc.get("data"), dict)
        else None
    )
    if not isinstance(jwt, str) or not jwt:
        raise PlanError("Komodo LoginLocalUser did not return a JWT")

    servers_raw = _post("/read/ListServers", {"limit": 0}, jwt=jwt)
    if not isinstance(servers_raw, list):
        raise PlanError("Komodo ListServers returned invalid payload")
    existing_id: str | None = None
    for entry in servers_raw:
        if isinstance(entry, dict) and entry.get("name") == server_name:
            raw_id = entry.get("id")
            if isinstance(raw_id, str) and raw_id:
                existing_id = raw_id
                break

    if dry_run:
        return {
            "schema": "fleet-manager.komodo-server-enrollment",
            "version": 1,
            "server_name": server_name,
            "server_id": existing_id,
            "created": False,
            "would_create": existing_id is None,
            "public_key_updated": False,
            "would_update_public_key": True,
            "state": "DryRun",
            "dry_run": True,
        }

    created = False
    if existing_id is None:
        config: dict[str, Any] = {"enabled": True}
        if region is not None:
            config["region"] = region
        created_doc = _post(
            "/write/CreateServer",
            {"name": server_name, "config": config},
            jwt=jwt,
        )
        if not isinstance(created_doc, dict):
            raise PlanError("Komodo CreateServer returned invalid payload")
        raw_oid = created_doc.get("_id")
        server_id = raw_oid.get("$oid") if isinstance(raw_oid, dict) else created_doc.get("id")
        if not isinstance(server_id, str) or not server_id:
            raise PlanError("Komodo CreateServer did not return a server ID")
        created = True
    else:
        server_id = existing_id

    _post(
        "/write/UpdateServerPublicKey",
        {"server": server_id, "public_key": clean_pubkey},
        jwt=jwt,
    )

    observed_state = "Unchecked"
    if wait_ok:
        for _ in range(max_polls):
            state_doc = _post("/read/GetServerState", {"server": server_id}, jwt=jwt)
            status = state_doc.get("status") if isinstance(state_doc, dict) else None
            if isinstance(status, str) and status:
                observed_state = status
            if observed_state == "Ok":
                break
            sleep(poll_interval_seconds)
        if observed_state != "Ok":
            raise PlanError(
                f"Komodo server {server_name} did not reach Ok state (last={observed_state})"
            )

    return {
        "schema": "fleet-manager.komodo-server-enrollment",
        "version": 1,
        "server_name": server_name,
        "server_id": server_id,
        "created": created,
        "public_key_updated": True,
        "state": observed_state,
        "dry_run": False,
    }
