"""Deterministic rootless Podman Quadlet renderer for the host-native bootstrap ring.

The irreducible bootstrap ring runs directly under rootless systemd Quadlets so
``fleet-manager`` can inspect and recover the host control plane even while
Gateway and Vault relays are unavailable:

- ``fleet-bootstrap.network`` — private bridge network for Komodo Core/Mongo/Periphery.
- ``fleet-gateway.container`` — Fleet Gateway service (composed with
  ``gateway_ssh.gateway_role.render_podman_quadlet`` conventions).
- ``komodo-mongo.container`` — internal-only MongoDB backing Komodo Core.
- ``komodo-core.container`` — Komodo Core bound strictly to loopback.
- ``komodo-periphery.container`` — Komodo Periphery pointed at rootless ``podman.sock``.

All unit files forbid plaintext secrets in ``Environment=`` and reference secrets
strictly via host-local ``EnvironmentFile=`` and Podman ``Secret=`` mounts.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .planning import PlanError, digest, identifier, integer
from .podman_verifier import verify_rootless_podman_socket

BOOTSTRAP_RING_SCHEMA = "fleet-manager.bootstrap-ring-quadlets.v1"
DEFAULT_GATEWAY_CONTAINER_UID = 10001
DEFAULT_GATEWAY_CONTAINER_GID = 10001

_POSIX_USER = re.compile(r"[a-z_][a-z0-9_-]{0,31}\Z")
_IMAGE_DIGEST = re.compile(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}\Z")
_SECRET_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}\Z")
_SENSITIVE_ENV_TOKENS = (
    "PASSWORD",
    "PASSWD",
    "SECRET",
    "TOKEN",
    "API_KEY",
    "PRIVATE_KEY",
    "JWT",
)

REQUIRED_KOMODO_SECRETS = (
    "admin_username",
    "admin_password",
    "database_username",
    "database_password",
    "jwt_secret",
    "webhook_secret",
)


def _validate_abs_posix(path: object, label: str) -> str:
    if type(path) is not str or not path.startswith("/"):
        raise PlanError(f"{label} must be an absolute POSIX path")
    if len(path) > 512 or any(ord(ch) < 32 or ch in "$%:\r\n\0" for ch in path):
        raise PlanError(f"{label} contains unsupported characters")
    if path != "/" and path.endswith("/"):
        raise PlanError(f"{label} must not end with a trailing slash")
    parts = path.split("/")
    if ".." in parts or "." in parts or "//" in path:
        raise PlanError(f"{label} must be a normalized absolute POSIX path")
    if path in ("/", "/etc", "/root", "/proc", "/sys", "/dev"):
        raise PlanError(f"{label} cannot target a forbidden host root path")
    return path


def _validate_image(image: object, label: str) -> str:
    if type(image) is not str or not _IMAGE_DIGEST.fullmatch(image):
        raise PlanError(f"{label} must be an immutable @sha256 image reference")
    return image


def _validate_secret_name(name: object, label: str) -> str:
    if type(name) is not str or not _SECRET_NAME.fullmatch(name):
        raise PlanError(f"{label} must be a bounded Podman secret name")
    return name


@dataclass(frozen=True)
class BootstrapRingSpec:
    """Declarative specification for the host-native rootless Podman bootstrap ring."""

    domain: str
    controller: str
    service_user: str
    service_uid: int
    service_gid: int
    linger_enabled: bool
    state_root: str
    gateway_image: str
    mongo_image: str
    core_image: str
    periphery_image: str
    gateway_env_file: str
    core_env_file: str
    periphery_env_file: str
    podman_socket: str | None = None
    core_port: int = 9120
    network_name: str = "fleet-bootstrap"
    selinux_label: str = "Z"
    secret_prefix: str = "fleet-komodo"
    server_name: str | None = None
    gateway_config_dir: str | None = None
    gateway_state_dir: str | None = None
    gateway_tls_dir: str | None = None
    gateway_container_uid: int = DEFAULT_GATEWAY_CONTAINER_UID
    gateway_container_gid: int = DEFAULT_GATEWAY_CONTAINER_GID

    @property
    def effective_podman_socket(self) -> str:
        if self.podman_socket is not None:
            return self.podman_socket
        return f"/run/user/{self.service_uid}/podman/podman.sock"

    @property
    def effective_server_name(self) -> str:
        return self.server_name if self.server_name is not None else self.controller

    @property
    def effective_gateway_config_dir(self) -> str:
        if self.gateway_config_dir is not None:
            return self.gateway_config_dir
        return f"{self.state_root}/gateway/config"

    @property
    def effective_gateway_state_dir(self) -> str:
        if self.gateway_state_dir is not None:
            return self.gateway_state_dir
        return f"{self.state_root}/gateway/state"

    @property
    def linger_command(self) -> str:
        return f"loginctl enable-linger {self.service_user}"

    def secret_ref(self, logical_name: str) -> str:
        return f"{self.secret_prefix}-{logical_name.replace('_', '-')}"


def verify_bootstrap_ring_spec(spec: BootstrapRingSpec) -> dict[str, Any]:
    """Validate all rootless, linger, socket, image, and secret-hygiene preconditions."""
    if type(spec) is not BootstrapRingSpec:
        raise PlanError("Bootstrap ring requires a BootstrapRingSpec instance")
    identifier(spec.domain, "bootstrap ring domain")
    identifier(spec.controller, "bootstrap ring controller")
    identifier(spec.effective_server_name, "bootstrap ring server_name")
    identifier(spec.network_name, "bootstrap ring network_name")
    _validate_secret_name(spec.secret_prefix, "bootstrap ring secret_prefix")

    if (type(spec.service_user) is not str
            or not _POSIX_USER.fullmatch(spec.service_user)
            or spec.service_user == "root"):
        raise PlanError("Bootstrap ring service_user must be a valid non-root POSIX user")
    integer(spec.service_uid, "bootstrap ring service_uid", minimum=1000, maximum=65533)
    integer(spec.service_gid, "bootstrap ring service_gid", minimum=1000, maximum=65533)
    integer(
        spec.gateway_container_uid,
        "bootstrap ring gateway_container_uid",
        minimum=1000,
        maximum=65533,
    )
    integer(
        spec.gateway_container_gid,
        "bootstrap ring gateway_container_gid",
        minimum=1000,
        maximum=65533,
    )
    if type(spec.linger_enabled) is not bool:
        raise PlanError("Bootstrap ring linger_enabled must be explicit boolean")
    if not spec.linger_enabled:
        raise PlanError(
            "Bootstrap ring requires rootless systemd linger precondition "
            f"({spec.linger_command})"
        )

    integer(spec.core_port, "bootstrap ring core_port", minimum=1024, maximum=65535)
    if spec.selinux_label not in ("Z", "z", "none"):
        raise PlanError("Bootstrap ring selinux_label must be 'Z', 'z', or 'none'")

    socket_path = verify_rootless_podman_socket(spec.effective_podman_socket)
    expected_uid_segment = f"/run/user/{spec.service_uid}/"
    if not socket_path.startswith(expected_uid_segment):
        raise PlanError("Bootstrap ring podman_socket UID must match service_uid")

    state_root = _validate_abs_posix(spec.state_root, "bootstrap ring state_root")
    gw_config_dir = _validate_abs_posix(
        spec.effective_gateway_config_dir, "bootstrap ring gateway_config_dir"
    )
    gw_state_dir = _validate_abs_posix(
        spec.effective_gateway_state_dir, "bootstrap ring gateway_state_dir"
    )
    gw_dirs = [gw_config_dir, gw_state_dir]
    if spec.gateway_tls_dir is not None:
        gw_dirs.append(_validate_abs_posix(spec.gateway_tls_dir, "bootstrap ring gateway_tls_dir"))
    for idx, first in enumerate(gw_dirs):
        for second in gw_dirs[idx + 1:]:
            if first == second or first.startswith(second + "/") or second.startswith(first + "/"):
                raise PlanError("Bootstrap ring gateway config, state, and TLS directories must be disjoint")
    env_files = (
        _validate_abs_posix(spec.gateway_env_file, "bootstrap ring gateway_env_file"),
        _validate_abs_posix(spec.core_env_file, "bootstrap ring core_env_file"),
        _validate_abs_posix(spec.periphery_env_file, "bootstrap ring periphery_env_file"),
    )
    if len(set(env_files)) != len(env_files):
        raise PlanError("Bootstrap ring EnvironmentFile paths must be distinct")

    for label, img in (
        ("gateway_image", spec.gateway_image),
        ("mongo_image", spec.mongo_image),
        ("core_image", spec.core_image),
        ("periphery_image", spec.periphery_image),
    ):
        _validate_image(img, f"bootstrap ring {label}")

    secrets = {name: spec.secret_ref(name) for name in REQUIRED_KOMODO_SECRETS}
    for name, ref in secrets.items():
        _validate_secret_name(ref, f"bootstrap ring secret {name}")

    return {
        "schema": BOOTSTRAP_RING_SCHEMA,
        "domain": spec.domain,
        "controller": spec.controller,
        "service_user": spec.service_user,
        "service_uid": spec.service_uid,
        "service_gid": spec.service_gid,
        "gateway_container_uid": spec.gateway_container_uid,
        "gateway_container_gid": spec.gateway_container_gid,
        "linger_verified": True,
        "linger_command": spec.linger_command,
        "podman_socket": socket_path,
        "state_root": state_root,
        "gateway_config_dir": gw_config_dir,
        "gateway_state_dir": gw_state_dir,
        "gateway_tls_dir": spec.gateway_tls_dir,
        "network_name": spec.network_name,
        "core_port": spec.core_port,
        "secrets": secrets,
    }


def _vol(source: str, target: str, *, selinux_label: str, read_only: bool = False) -> str:
    opts: list[str] = []
    if read_only:
        opts.append("ro")
    if selinux_label in ("Z", "z"):
        opts.append(selinux_label)
    suffix = ":" + ",".join(opts) if opts else ""
    return f"Volume={source}:{target}{suffix}"


def _shared_selinux_label(selinux_label: str) -> str:
    return "z" if selinux_label in ("Z", "z") else "none"


def _assert_no_plaintext_secret_env(unit_name: str, content: str) -> None:
    """Fail-closed post-render guard against plaintext secrets in Environment= lines."""
    for line in content.splitlines():
        if not line.startswith("Environment="):
            continue
        assignment = line[len("Environment="):]
        key, sep, value = assignment.partition("=")
        if not sep:
            raise PlanError(f"Bootstrap Quadlet {unit_name} has malformed Environment= line")
        upper = key.upper()
        if any(token in upper for token in _SENSITIVE_ENV_TOKENS):
            allowed_file_ref = (
                (upper.endswith("_FILE") and value.startswith("/run/secrets/"))
                or value.startswith("file:/config/keys/")
            )
            if not allowed_file_ref:
                raise PlanError(
                    f"Bootstrap Quadlet {unit_name} forbids plaintext secret in Environment="
                )


def _render_network(spec: BootstrapRingSpec) -> str:
    lines = [
        "# Managed by fleet-manager bootstrap-quadlets; do not edit by hand.",
        f"# Domain: {spec.domain}  Controller: {spec.controller}",
        "[Unit]",
        f"Description=Fleet bootstrap ring private network ({spec.domain})",
        "",
        "[Network]",
        f"NetworkName={spec.network_name}",
        "Driver=bridge",
        f"Label=io.fleet-manager.domain={spec.domain}",
        "Label=io.fleet-manager.ring=bootstrap",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _render_gateway(spec: BootstrapRingSpec) -> str:
    gw_config = spec.effective_gateway_config_dir
    gw_state = spec.effective_gateway_state_dir
    mounts = [
        _vol(gw_config, "/config", selinux_label=spec.selinux_label, read_only=True),
        *(
            [_vol(spec.gateway_tls_dir, "/run/tls", selinux_label=spec.selinux_label, read_only=True)]
            if spec.gateway_tls_dir is not None
            else []
        ),
        _vol(gw_state, "/state", selinux_label=spec.selinux_label),
    ]
    lines = [
        "# Managed by fleet-manager bootstrap-quadlets; do not edit by hand.",
        f"# Domain: {spec.domain}  Controller: {spec.controller}",
        f"# Precondition: {spec.linger_command}",
        "[Unit]",
        f"Description=Fleet Gateway bootstrap service ({spec.domain})",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Container]",
        f"Image={spec.gateway_image}",
        f"ContainerName=fleet-gateway-{spec.domain}",
        f"User={spec.gateway_container_uid}:{spec.gateway_container_gid}",
        f"UserNS=keep-id:uid={spec.gateway_container_uid},gid={spec.gateway_container_gid}",
        f"EnvironmentFile={spec.gateway_env_file}",
        *mounts,
        "Network=host",
        "ReadOnly=true",
        "NoNewPrivileges=true",
        "Label=io.fleet-manager.ring=bootstrap",
        "Label=io.fleet-manager.role=fleet-gateway",
        "Label=komodo.skip=true",
        "",
        "[Service]",
        "Restart=always",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _render_mongo(spec: BootstrapRingSpec) -> str:
    mongo_data = f"{spec.state_root}/komodo/mongo-data"
    mongo_config = f"{spec.state_root}/komodo/mongo-config"
    lines = [
        "# Managed by fleet-manager bootstrap-quadlets; do not edit by hand.",
        f"# Domain: {spec.domain}  Controller: {spec.controller}",
        f"# Precondition: {spec.linger_command}",
        "[Unit]",
        f"Description=Komodo MongoDB bootstrap service ({spec.domain})",
        f"After=network-online.target {spec.network_name}-network.service",
        f"Requires={spec.network_name}-network.service",
        "",
        "[Container]",
        f"Image={spec.mongo_image}",
        "ContainerName=komodo-mongo",
        f"User={spec.service_uid}:{spec.service_gid}",
        f"UserNS=keep-id:uid={spec.service_uid},gid={spec.service_gid}",
        f"Network={spec.network_name}.network",
        f"Secret={spec.secret_ref('database_username')},type=mount,target=/run/secrets/database_username",
        f"Secret={spec.secret_ref('database_password')},type=mount,target=/run/secrets/database_password",
        "Environment=MONGO_INITDB_ROOT_USERNAME_FILE=/run/secrets/database_username",
        "Environment=MONGO_INITDB_ROOT_PASSWORD_FILE=/run/secrets/database_password",
        _vol(mongo_data, "/data/db", selinux_label=spec.selinux_label),
        _vol(mongo_config, "/data/configdb", selinux_label=spec.selinux_label),
        "NoNewPrivileges=true",
        "Label=komodo.skip=true",
        "Label=io.fleet-manager.ring=bootstrap",
        "Label=io.fleet-manager.role=komodo-mongo",
        "",
        "[Service]",
        "Restart=always",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _render_core(spec: BootstrapRingSpec) -> str:
    keys_dir = f"{spec.state_root}/komodo/keys"
    backups_dir = f"{spec.state_root}/komodo/backups"
    lines = [
        "# Managed by fleet-manager bootstrap-quadlets; do not edit by hand.",
        f"# Domain: {spec.domain}  Controller: {spec.controller}",
        f"# Precondition: {spec.linger_command}",
        "[Unit]",
        f"Description=Komodo Core bootstrap service ({spec.domain})",
        "After=network-online.target komodo-mongo.service",
        "Requires=komodo-mongo.service",
        "",
        "[Container]",
        f"Image={spec.core_image}",
        "ContainerName=komodo-core",
        f"User={spec.service_uid}:{spec.service_gid}",
        f"UserNS=keep-id:uid={spec.service_uid},gid={spec.service_gid}",
        f"Network={spec.network_name}.network",
        f"PublishPort=127.0.0.1:{spec.core_port}:9120",
        f"EnvironmentFile={spec.core_env_file}",
        *(
            f"Secret={spec.secret_ref(name)},type=mount,target=/run/secrets/{name}"
            for name in REQUIRED_KOMODO_SECRETS
        ),
        "Environment=KOMODO_DATABASE_ADDRESS=komodo-mongo:27017",
        "Environment=KOMODO_DATABASE_USERNAME_FILE=/run/secrets/database_username",
        "Environment=KOMODO_DATABASE_PASSWORD_FILE=/run/secrets/database_password",
        "Environment=KOMODO_INIT_ADMIN_USERNAME_FILE=/run/secrets/admin_username",
        "Environment=KOMODO_INIT_ADMIN_PASSWORD_FILE=/run/secrets/admin_password",
        "Environment=KOMODO_JWT_SECRET_FILE=/run/secrets/jwt_secret",
        "Environment=KOMODO_WEBHOOK_SECRET_FILE=/run/secrets/webhook_secret",
        "Environment=KOMODO_PERIPHERY_PUBLIC_KEY=file:/config/keys/periphery.pub",
        f"Environment=KOMODO_FIRST_SERVER_NAME={spec.effective_server_name}",
        f"Environment=KOMODO_HOST=http://127.0.0.1:{spec.core_port}",
        "Environment=KOMODO_LOCAL_AUTH=true",
        "Environment=KOMODO_DISABLE_USER_REGISTRATION=true",
        _vol(keys_dir, "/config/keys", selinux_label=_shared_selinux_label(spec.selinux_label)),
        _vol(backups_dir, "/backups", selinux_label=spec.selinux_label),
        "NoNewPrivileges=true",
        "Label=komodo.skip=true",
        "Label=io.fleet-manager.ring=bootstrap",
        "Label=io.fleet-manager.role=komodo-core",
        "",
        "[Service]",
        "Restart=always",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def _render_periphery(spec: BootstrapRingSpec) -> str:
    keys_dir = f"{spec.state_root}/komodo/keys"
    periphery_root = f"{spec.state_root}/komodo/periphery"
    socket_path = spec.effective_podman_socket
    lines = [
        "# Managed by fleet-manager bootstrap-quadlets; do not edit by hand.",
        f"# Domain: {spec.domain}  Controller: {spec.controller}",
        f"# Precondition: {spec.linger_command}",
        "[Unit]",
        f"Description=Komodo Periphery bootstrap service ({spec.domain})",
        "After=network-online.target podman.socket komodo-core.service",
        "Requires=podman.socket",
        "Wants=komodo-core.service",
        "",
        "[Container]",
        f"Image={spec.periphery_image}",
        "ContainerName=komodo-periphery",
        f"User={spec.service_uid}:{spec.service_gid}",
        f"UserNS=keep-id:uid={spec.service_uid},gid={spec.service_gid}",
        f"Network={spec.network_name}.network",
        f"EnvironmentFile={spec.periphery_env_file}",
        "Environment=PERIPHERY_PRIVATE_KEY=file:/config/keys/periphery.key",
        "Environment=PERIPHERY_CORE_ADDRESS=ws://komodo-core:9120",
        f"Environment=PERIPHERY_CONNECT_AS={spec.effective_server_name}",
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
    return "\n".join(lines)


def render_bootstrap_ring_quadlets(spec: BootstrapRingSpec) -> dict[str, str]:
    """Deterministically render rootless systemd Quadlets for the bootstrap ring."""
    verify_bootstrap_ring_spec(spec)
    units = {
        f"{spec.network_name}.network": _render_network(spec),
        "fleet-gateway.container": _render_gateway(spec),
        "komodo-core.container": _render_core(spec),
        "komodo-mongo.container": _render_mongo(spec),
        "komodo-periphery.container": _render_periphery(spec),
    }
    for filename, content in units.items():
        _assert_no_plaintext_secret_env(filename, content)
    return dict(sorted(units.items()))


def bootstrap_ring_digest(spec: BootstrapRingSpec) -> str:
    """Return a canonical SHA-256 digest over the verified bootstrap ring Quadlets."""
    return digest({
        "schema": BOOTSTRAP_RING_SCHEMA,
        "units": render_bootstrap_ring_quadlets(spec),
    })


__all__ = [
    "BOOTSTRAP_RING_SCHEMA",
    "DEFAULT_GATEWAY_CONTAINER_GID",
    "DEFAULT_GATEWAY_CONTAINER_UID",
    "REQUIRED_KOMODO_SECRETS",
    "BootstrapRingSpec",
    "bootstrap_ring_digest",
    "render_bootstrap_ring_quadlets",
    "verify_bootstrap_ring_spec",
]
