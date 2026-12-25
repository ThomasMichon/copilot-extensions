"""Podman 5.x-aware Komodo 2.3.4 inspect verifier with zero Docker-daemon dependency.

Komodo 2.3.4 speaks the Docker REST API over a rootless ``podman.sock`` and invokes
Compose v2 against that socket. Podman 5.x diverges from Docker Engine on several
inspect payload shapes:

1. ``HostConfig.NanoCpus`` may be ``0`` when ``CpuPeriod`` is non-default, with the
   effective CPU limit expressed via ``CpuQuota`` and ``CpuPeriod``.
2. ``InspectVolume`` for local rootless volumes may omit ``ClusterVolume``, report
   ``Options: None`` or ``{}``, include ``"Anonymous": false``, and place
   ``Mountpoint`` under rootless ``$HOME/.local/share/containers/storage/volumes/``.
3. Image IDs may be reported as raw 64-char hex or ``sha256:<64-hex>``.
4. Rootless custody and SELinux mount labels (``:Z`` / ``:z`` or explicit mode)
   must be verified explicitly without silently relaxing isolation checks.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .planning import PlanError, canonical, decode, integer

_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_SHA256 = re.compile(r"sha256:[0-9a-f]{64}\Z")
_VOLUME_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}\Z")
_ROOTLESS_SOCKET = re.compile(r"/run/user/([1-9][0-9]{2,9})/podman/podman\.sock\Z")
_FORBIDDEN_SOCKETS = frozenset({
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/run/podman/podman.sock",
})
_FORBIDDEN_VOLUME_PREFIXES = (
    "/var/lib/docker",
    "/var/lib/containers",
    "/root",
    "/etc",
    "/proc",
    "/sys",
    "/dev",
)
_ALLOWED_SELINUX_MODES = frozenset({"Z", "z", "none"})


def normalize_image_digest(value: object, *, label: str = "Podman image digest") -> str:
    """Normalize raw 64-hex or ``sha256:<64-hex>`` to canonical ``sha256:<64-hex>``."""
    if type(value) is not str:
        raise PlanError(f"{label} must be an immutable sha256 digest")
    if _SHA256.fullmatch(value):
        return value
    if _HEX64.fullmatch(value):
        return "sha256:" + value
    raise PlanError(f"{label} is not a canonical sha256 digest")


def verify_podman_image_digest(observed: object, expected: str) -> str:
    """Require an exact canonical SHA-256 digest match between observed and expected."""
    canonical_expected = normalize_image_digest(expected, label="Expected image digest")
    canonical_observed = normalize_image_digest(observed, label="Observed Podman image digest")
    if canonical_observed != canonical_expected:
        raise PlanError("Podman observed image digest does not match selected immutable digest")
    return canonical_observed


def verify_rootless_podman_socket(socket_path: object) -> str:
    """Verify a rootless user Podman socket path and refuse Docker or rootful sockets."""
    if type(socket_path) is not str or not socket_path.startswith("/") or ".." in socket_path.split("/"):
        raise PlanError("Podman socket path must be a canonical absolute POSIX path")
    if any(ord(ch) < 32 or ch in "$%:\r\n" for ch in socket_path):
        raise PlanError("Podman socket path contains unsupported characters")
    if socket_path in _FORBIDDEN_SOCKETS or socket_path.startswith("/run/user/0/"):
        raise PlanError("Podman rootless custody refuses Docker or rootful sockets")
    match = _ROOTLESS_SOCKET.fullmatch(socket_path)
    if match is None:
        raise PlanError("Podman socket must be a non-root user runtime socket")
    uid = int(match.group(1))
    if not 1000 <= uid < 65534:
        raise PlanError("Podman socket UID must be a non-root user UID")
    return socket_path


def verify_podman_engine_observation(
    raw: object,
    *,
    expected_socket: str,
    expected_server_public_key: str | None = None,
) -> dict[str, Any]:
    """Authenticate target-host rootless Podman engine, UID, socket, and Periphery key evidence."""
    verify_rootless_podman_socket(expected_socket)
    if type(raw) is not bytes or not raw:
        raise PlanError("Podman workload requires canonical engine_observation JSON bytes")
    parsed = decode(raw)
    if not isinstance(parsed, dict) or canonical(parsed) != raw:
        raise PlanError("Podman engine_observation must be canonical JSON bytes")
    required = {"engine", "rootless", "uid", "socket", "server_public_key"}
    if set(parsed) != required:
        raise PlanError("Podman engine_observation has missing or unsupported fields")
    if parsed["engine"] != "podman":
        raise PlanError("Podman engine_observation must attest engine='podman'")
    if parsed["rootless"] is not True:
        raise PlanError("Podman engine_observation must attest rootless=True")
    uid = parsed["uid"]
    if type(uid) is not int or not 1000 <= uid < 65534:
        raise PlanError("Podman engine_observation uid must be a non-root user UID")
    socket_path = verify_rootless_podman_socket(parsed["socket"])
    if socket_path != expected_socket or not socket_path.startswith(f"/run/user/{uid}/"):
        raise PlanError("Podman engine_observation socket or uid differs from selected podman_socket")
    pub_key = parsed["server_public_key"]
    if type(pub_key) is not str or not pub_key or any(ord(ch) < 32 for ch in pub_key):
        raise PlanError("Podman engine_observation server_public_key is invalid")
    if expected_server_public_key is not None and pub_key != expected_server_public_key:
        raise PlanError("Podman engine_observation server_public_key differs from live Periphery identity")
    return {
        "engine": "podman",
        "rootless": True,
        "uid": uid,
        "socket": socket_path,
        "server_public_key": pub_key,
    }


def verify_podman_container_limits(
    host_config: object,
    *,
    expected_cpu_millis: int,
    expected_memory_bytes: int,
) -> dict[str, int]:
    """Verify Podman ``HostConfig`` CPU and memory limits, including CpuQuota/CpuPeriod."""
    integer(expected_cpu_millis, "expected CPU millis", minimum=100, maximum=64000)
    integer(expected_memory_bytes, "expected memory bytes", minimum=134217728, maximum=137438953472)
    if not isinstance(host_config, dict):
        raise PlanError("Podman container HostConfig inspection is incomplete")

    if host_config.get("Privileged") is not False:
        raise PlanError("Podman container must not run privileged")
    if host_config.get("PidMode", "") not in ("", None, "private"):
        raise PlanError("Podman container PidMode must remain isolated")
    if host_config.get("UsernsMode", "") == "host":
        raise PlanError("Podman rootless container cannot disable user namespace isolation")

    memory = host_config.get("Memory")
    memory_swap = host_config.get("MemorySwap")
    if type(memory) is not int or memory != expected_memory_bytes:
        raise PlanError("Podman container memory limit differs from selected workload")
    if type(memory_swap) is not int or memory_swap != expected_memory_bytes:
        raise PlanError("Podman container memory swap limit differs from selected workload")

    nano_cpus = host_config.get("NanoCpus")
    cpu_quota = host_config.get("CpuQuota")
    cpu_period = host_config.get("CpuPeriod")
    effective_cpu_millis: int | None = None

    if type(nano_cpus) is int and nano_cpus > 0:
        if nano_cpus != expected_cpu_millis * 1_000_000:
            raise PlanError("Podman container NanoCpus limit differs from selected workload")
        effective_cpu_millis = expected_cpu_millis
        if cpu_period is not None and (type(cpu_period) is not int or cpu_period < 0):
            raise PlanError("Podman container CpuPeriod value is invalid")
        if cpu_quota is not None:
            if type(cpu_quota) is not int:
                raise PlanError("Podman container CpuQuota value is invalid")
            if cpu_quota < 0:
                raise PlanError("Podman container CpuQuota contradicts NanoCpus")
            if cpu_quota > 0:
                if type(cpu_period) is not int or cpu_period <= 0:
                    raise PlanError("Podman container CpuQuota requires positive CpuPeriod")
                quota_millis = round((cpu_quota / cpu_period) * 1000)
                if quota_millis != expected_cpu_millis:
                    raise PlanError("Podman container CpuQuota/CpuPeriod disagrees with NanoCpus")
    elif nano_cpus is None or (type(nano_cpus) is int and nano_cpus == 0):
        if (type(cpu_quota) is not int or cpu_quota <= 0
                or type(cpu_period) is not int or cpu_period <= 0):
            raise PlanError("Podman container CPU limit is missing (neither NanoCpus nor CpuQuota/CpuPeriod)")
        effective_cpu_millis = round((cpu_quota / cpu_period) * 1000)
        if effective_cpu_millis != expected_cpu_millis:
            raise PlanError("Podman container effective CpuQuota/CpuPeriod differs from selected workload")
    else:
        raise PlanError("Podman container NanoCpus value is invalid")

    return {
        "effective_cpu_millis": effective_cpu_millis,
        "memory_bytes": memory,
        "memory_swap_bytes": memory_swap,
    }


def _is_forbidden_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def verify_podman_volume_identity(
    value: object,
    *,
    require_rootless_storage: bool = False,
) -> dict[str, Any]:
    """Authenticate a Podman local persistent volume record and return canonical identity."""
    if not isinstance(value, dict):
        raise PlanError("Podman existing persistent volume identity is unavailable")
    name = value.get("Name")
    if type(name) is not str or not _VOLUME_NAME.fullmatch(name):
        raise PlanError("Podman persistent volume name is invalid")
    if value.get("Driver") != "local" or value.get("Scope") != "local":
        raise PlanError("Podman persistent volume must use local driver and scope")
    if value.get("ClusterVolume") is not None:
        raise PlanError("Podman persistent volume cannot use ClusterVolume")
    anonymous = value.get("Anonymous")
    if anonymous is not None and anonymous is not False:
        raise PlanError("Podman persistent volume cannot be anonymous")
    options = value.get("Options")
    if options is None:
        canonical_options: dict[str, Any] = {}
    elif isinstance(options, dict) and options == {}:
        canonical_options = {}
    else:
        raise PlanError("Podman persistent volume options must be empty")
    created_at = value.get("CreatedAt")
    mountpoint = value.get("Mountpoint")
    if type(created_at) is not str or not created_at:
        raise PlanError("Podman persistent volume CreatedAt is unavailable")
    if (type(mountpoint) is not str or not mountpoint.startswith("/")
            or ".." in mountpoint.split("/")
            or any(ord(ch) < 32 for ch in mountpoint)):
        raise PlanError("Podman persistent volume Mountpoint is invalid")
    if _is_forbidden_prefix(mountpoint, _FORBIDDEN_VOLUME_PREFIXES):
        raise PlanError("Podman persistent volume Mountpoint violates rootless storage custody")
    if require_rootless_storage and "/containers/storage/volumes/" not in mountpoint:
        raise PlanError("Podman persistent volume Mountpoint is not under rootless container storage")
    labels = value.get("Labels")
    if labels is None:
        canonical_labels: dict[str, Any] = {}
    elif isinstance(labels, dict):
        canonical_labels = dict(labels)
    else:
        raise PlanError("Podman persistent volume Labels must be a mapping")
    return {
        "Name": name,
        "Driver": "local",
        "Scope": "local",
        "Options": canonical_options,
        "CreatedAt": created_at,
        "Mountpoint": mountpoint,
        "Labels": canonical_labels,
    }


def mount_matches_selinux_mode(mount: Mapping[str, Any], expected_mode: str) -> bool:
    """Verify a mount's inspected Mode/Options carry the exact requested SELinux label."""
    if expected_mode not in _ALLOWED_SELINUX_MODES:
        raise PlanError("Unsupported SELinux label mode")
    mode_raw = mount.get("Mode")
    tokens: set[str] = set()
    if isinstance(mode_raw, str) and mode_raw:
        tokens.update(part.strip() for part in mode_raw.split(",") if part.strip())
    options = mount.get("Options")
    if isinstance(options, list):
        for opt in options:
            if isinstance(opt, str):
                tokens.update(part.strip() for part in opt.split(",") if part.strip())
    if expected_mode == "Z":
        return "Z" in tokens and "z" not in tokens
    if expected_mode == "z":
        return "z" in tokens and "Z" not in tokens
    return "Z" not in tokens and "z" not in tokens


def _parse_env(items: object) -> dict[str, str]:
    result: dict[str, str] = {}
    if not isinstance(items, list):
        raise PlanError("Podman container environment is unavailable")
    for item in items:
        if not isinstance(item, str):
            raise PlanError("Podman container environment is unavailable")
        key, separator, value = item.partition("=")
        if not separator or key in result:
            raise PlanError("Podman container environment is ambiguous")
        result[key] = value
    return result


def _is_valid_posix_path_value(value: str) -> bool:
    if not value or len(value) > 512 or not value.startswith("/"):
        return False
    if any(ord(ch) < 32 for ch in value):
        return False
    parts = value.split("/")
    return ".." not in parts and "." not in parts


_PODMAN_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _is_valid_default_path_env(value: str) -> bool:
    return value == _PODMAN_DEFAULT_PATH


def _verify_podman_network(
    container: Mapping[str, Any],
    host: Mapping[str, Any],
    expected_network: str,
) -> None:
    network_mode = host.get("NetworkMode")
    net_settings = container.get("NetworkSettings")
    attached = net_settings.get("Networks") if isinstance(net_settings, Mapping) else None
    if network_mode == expected_network:
        if attached is not None and (
            not isinstance(attached, Mapping) or set(attached) != {expected_network}
        ):
            raise PlanError("Podman current container network attachment differs from selected workload")
        return
    if network_mode == "bridge":
        if not isinstance(attached, Mapping) or set(attached) != {expected_network}:
            raise PlanError("Podman current container bridge network attachment differs from selected workload")
        return
    raise PlanError("Podman current container runtime policy differs from selected workload")


def _verify_podman_environment(
    observed_env: Mapping[str, str],
    expected_env: Mapping[str, str],
    *,
    container_id: str,
    config_hostname: object,
    allow_implicit_tty_term: bool = False,
) -> None:
    for key, expected_value in expected_env.items():
        if observed_env.get(key) != expected_value:
            raise PlanError("Podman current container command or image configuration changed")
    extra_keys = set(observed_env) - set(expected_env)
    allowed_hostnames = {container_id[:12]}
    if isinstance(config_hostname, str) and config_hostname:
        allowed_hostnames.add(config_hostname)
    for key in extra_keys:
        val = observed_env[key]
        if key == "container":
            if val != "podman":
                raise PlanError("Podman current container command or image configuration changed")
        elif key == "HOSTNAME":
            if val not in allowed_hostnames:
                raise PlanError("Podman current container command or image configuration changed")
        elif key == "HOME":
            if not _is_valid_posix_path_value(val):
                raise PlanError("Podman current container command or image configuration changed")
        elif key == "PATH":
            if not _is_valid_default_path_env(val):
                raise PlanError("Podman current container command or image configuration changed")
        elif key == "TERM":
            if not allow_implicit_tty_term or val != "xterm":
                raise PlanError("Podman current container command or image configuration changed")
        elif key == "container_uuid":
            if not allow_implicit_tty_term or val != container_id[:32]:
                raise PlanError("Podman current container command or image configuration changed")
        else:
            raise PlanError("Podman current container command or image configuration changed")


def _is_non_root_user_spec(user_spec: object) -> bool:
    """Return True only when user_spec explicitly names a non-root user component."""
    if type(user_spec) is not str:
        return False
    user_part = user_spec.split(":", 1)[0].strip().lower()
    if not user_part or user_part == "root":
        return False
    numeric = user_part.removeprefix("+")
    return not (numeric and numeric.isascii() and numeric.isdigit() and int(numeric) == 0)


def verify_podman_periphery_readback(
    container: object,
    *,
    image: object,
    expected_image: str,
    expected_image_id: str,
    expected_cpu_millis: int,
    expected_memory_bytes: int,
    expected_owner: str,
    expected_project: str,
    expected_service: str,
    expected_volumes: Mapping[str, tuple[str, str, bool]],
    podman_socket: str,
    expected_config_mounts: Mapping[str, tuple[str, str]] | None = None,
    expected_config_revision: str | None = None,
    expected_extra_env: Mapping[str, str] | None = None,
    periphery: Mapping[str, Any] | None = None,
    expected_periphery_public_key: str | None = None,
    expected_periphery_version: str = "2.3.4",
    require_non_root_user: bool = False,
    trusted_systemd: bool = False,
    ready: bool = True,
) -> dict[str, Any]:
    """Verify Komodo 2.3.4 Periphery and container readback over rootless Podman."""
    verify_rootless_podman_socket(podman_socket)
    if periphery is not None:
        if not isinstance(periphery, Mapping):
            raise PlanError("Podman Periphery inspection payload is unavailable")
        if (periphery.get("version") != expected_periphery_version
                or periphery.get("docker_connected") is not True):
            raise PlanError("Podman Periphery version or socket readiness differs from selection")
        if (expected_periphery_public_key is not None
                and periphery.get("public_key") != expected_periphery_public_key):
            raise PlanError("Podman Periphery public key differs from selection")

    if (not isinstance(container, dict)
            or any(not isinstance(container.get(k), dict) for k in ("State", "Config", "HostConfig"))):
        raise PlanError("Podman current container inspection is incomplete")

    state: dict[str, Any] = container["State"]
    config: dict[str, Any] = container["Config"]
    host: dict[str, Any] = container["HostConfig"]
    labels = config.get("Labels") or {}
    if not isinstance(labels, dict):
        raise PlanError("Podman container labels are invalid")

    container_id = container.get("Id")
    if type(container_id) is not str or not container_id:
        raise PlanError("Podman container Id is missing")

    canonical_image_id = verify_podman_image_digest(container.get("Image"), expected_image_id)

    observed_ref = config.get("Image")
    if _SHA256.fullmatch(expected_image) or _HEX64.fullmatch(expected_image):
        verify_podman_image_digest(observed_ref, expected_image)
    elif observed_ref != expected_image:
        raise PlanError("Podman current container image reference differs from selection")

    if ready:
        if state.get("Running") is not True or state.get("Status") != "running":
            raise PlanError("Podman current container is not running")
        if type(state.get("Pid")) is not int or state["Pid"] <= 0 or not state.get("StartedAt"):
            raise PlanError("Podman current container process state is incomplete")
    if any(state.get(key) is not False for key in ("Paused", "Restarting", "Dead")):
        raise PlanError("Podman current container is in an unhealthy lifecycle state")

    if (labels.get("fleet-manager.owner") != expected_owner
            or labels.get("com.docker.compose.project") != expected_project
            or labels.get("com.docker.compose.service") != expected_service):
        raise PlanError("Podman current container ownership labels differ from selection")
    if (expected_config_revision is not None
            and labels.get("fleet-manager.config-revision") != expected_config_revision):
        raise PlanError("Podman current container config revision label differs from selection")

    allowed_caps: tuple[object, ...] = (
        (["SYS_ADMIN"], ["CAP_SYS_ADMIN"]) if trusted_systemd else (None, [])
    )
    restart_policy = host.get("RestartPolicy")
    if (restart_policy != {"Name": "unless-stopped", "MaximumRetryCount": 0}
            or host.get("CapAdd") not in allowed_caps
            or host.get("PortBindings") not in (None, {})):
        raise PlanError("Podman current container runtime policy differs from selected workload")
    _verify_podman_network(container, host, expected_project + "_default")

    limits = verify_podman_container_limits(
        host,
        expected_cpu_millis=expected_cpu_millis,
        expected_memory_bytes=expected_memory_bytes,
    )

    if not isinstance(image, dict) or not isinstance(image.get("Config"), dict):
        raise PlanError("Podman selected image configuration is unavailable")
    image_config: dict[str, Any] = image["Config"]

    expected_env = _parse_env(image_config.get("Env") or [])
    if trusted_systemd:
        expected_env["container"] = "docker"
    if expected_extra_env:
        expected_env.update(expected_extra_env)

    observed_user = config.get("User", "")
    if require_non_root_user and not _is_non_root_user_spec(observed_user):
        raise PlanError("Podman rootless container requires an explicit non-root user")

    _verify_podman_environment(
        _parse_env(config.get("Env") or []),
        expected_env,
        container_id=container_id,
        config_hostname=config.get("Hostname"),
        allow_implicit_tty_term=trusted_systemd,
    )
    if (any((config.get(key) or []) != (image_config.get(key) or [])
            for key in ("Cmd", "Entrypoint"))
            or observed_user != image_config.get("User", "")
            or config.get("Tty") is not trusted_systemd):
        raise PlanError("Podman current container command or image configuration changed")

    tmpfs = host.get("Tmpfs") or {}
    if not trusted_systemd:
        if tmpfs:
            raise PlanError("Podman current workload has unselected volatile storage")
    else:
        if not isinstance(tmpfs, dict) or set(tmpfs) != {"/run", "/run/lock"}:
            raise PlanError("Podman trusted systemd volatile storage is incomplete")
        safe_defaults = frozenset({"rw", "rprivate", "nodev", "tmpcopyup"})
        for path, size in (("/run", 268435456), ("/run/lock", 67108864)):
            raw_opts = tmpfs[path]
            if type(raw_opts) is not str or not raw_opts:
                raise PlanError("Podman trusted systemd volatile storage differs from selection")
            raw_tokens = raw_opts.split(",")
            if any(not token for token in raw_tokens):
                raise PlanError("Podman trusted systemd volatile storage differs from selection")
            options = set(raw_tokens)
            sizes = {f"size={size}", f"size={size // 1048576}m", f"size={size // 1024}k"}
            size_tokens = [token for token in raw_tokens if token.startswith("size=")]
            if (len(size_tokens) != 1 or size_tokens[0] not in sizes
                    or not {"exec", "nosuid"} <= options
                    or options - sizes - {"exec", "nosuid"} - safe_defaults):
                raise PlanError("Podman trusted systemd volatile storage differs from selection")

    config_mount_map: Mapping[str, tuple[str, str]] = (
        expected_config_mounts if expected_config_mounts is not None else {}
    )
    mounts = container.get("Mounts")
    if not isinstance(mounts, list):
        raise PlanError("Podman current container mounts are unavailable")

    found_volumes: dict[str, tuple[str, str, bool]] = {}
    found_configs: dict[str, str] = {}
    seen_destinations: set[str] = set()
    for mount in mounts:
        if not isinstance(mount, dict):
            raise PlanError("Podman current workload mount entry is malformed")
        destination = mount.get("Destination")
        if type(destination) is not str or not destination or destination in seen_destinations:
            raise PlanError("Podman current workload mounts are ambiguous")
        seen_destinations.add(destination)
        source = mount.get("Source")
        if isinstance(source, str) and (
            source in _FORBIDDEN_SOCKETS or source == "/" or source.startswith("/run/user/0/")
        ):
            raise PlanError("Podman current workload mounts a forbidden host socket or root")
        mount_type = mount.get("Type")
        if mount_type == "tmpfs" and trusted_systemd and destination in ("/run", "/run/lock"):
            continue
        if destination in expected_volumes:
            vol_name, vol_source, vol_ro = expected_volumes[destination]
            expected_rw = not vol_ro
            if (mount_type != "volume" or mount.get("Name") != vol_name
                    or mount.get("RW") is not expected_rw or source != vol_source):
                raise PlanError("Podman current workload storage differs from original volumes")
            found_volumes[destination] = (vol_name, vol_source, vol_ro)
        elif destination in config_mount_map:
            cfg_source, cfg_selinux = config_mount_map[destination]
            if mount_type != "bind" or mount.get("RW") is not False or source != cfg_source:
                raise PlanError("Podman current workload config mount differs from selection")
            if not mount_matches_selinux_mode(mount, cfg_selinux):
                raise PlanError("Podman current workload config mount lacks required SELinux label")
            found_configs[destination] = cfg_source
        else:
            raise PlanError("Podman current workload contains an unselected mount")

    if found_volumes != dict(expected_volumes):
        raise PlanError("Podman current workload persistent storage is incomplete")
    if set(found_configs) != set(config_mount_map):
        raise PlanError("Podman current workload config mounts are incomplete")

    return {
        "container_id": container_id,
        "image_id": canonical_image_id,
        "runtime_engine": "podman",
        **limits,
    }


__all__ = [
    "mount_matches_selinux_mode",
    "normalize_image_digest",
    "verify_podman_container_limits",
    "verify_podman_engine_observation",
    "verify_podman_image_digest",
    "verify_podman_periphery_readback",
    "verify_podman_volume_identity",
    "verify_rootless_podman_socket",
]
