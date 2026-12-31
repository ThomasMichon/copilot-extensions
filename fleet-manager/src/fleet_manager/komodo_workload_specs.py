"""Validated multi-container, extra-volume, and read-only config-mount specs for Komodo stacks."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .planning import PlanError, canonical, decode, digest, integer
from .podman_verifier import (
    mount_matches_selinux_mode,
    normalize_image_digest,
    verify_podman_periphery_readback,
)

MAX_EXTRA_VOLUMES = 16
MAX_CONFIG_MOUNTS = 32
MAX_COMPANION_SERVICES = 4
MAX_ENV_VARS = 64
CONFIG_REVISION_LABEL = "fleet-manager.config-revision"

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}\Z")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CONFIG_REVISION = re.compile(r"[0-9a-f]{64}\Z")
_ENV_KEY = re.compile(r"[A-Z_][A-Z0-9_]{0,63}\Z")
_ALLOWED_RETENTION = frozenset({"preserve-on-delete"})
_ALLOWED_SELINUX = frozenset({"Z", "z", "none"})

_FORBIDDEN_TARGET_PREFIXES = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/var/run",
    "/run/podman",
    "/run/docker",
    "/root",
    "/boot",
    "/bin",
    "/sbin",
    "/usr",
    "/lib",
    "/lib64",
)

_FORBIDDEN_SOURCE_PREFIXES = (
    *_FORBIDDEN_TARGET_PREFIXES,
    "/run",
    "/var/lib/docker",
    "/var/lib/containers",
)

_SECRET_PATH_SEGMENTS = frozenset({
    ".env",
    ".ssh",
    ".aws",
    ".azure",
    ".gnupg",
    ".kube",
    ".agent-vault",
    ".copilot",
    ".docker",
    "secrets",
    "secret",
    "keys",
    "key",
    "private",
    "credentials",
    "credential",
    "authorized_keys",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "shadow",
    "passwd",
    ".netrc",
    ".htpasswd",
    "docker.sock",
    "podman.sock",
})

_SECRET_EXTENSIONS = (
    ".env",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".kdbx",
    ".secret",
)

_SECRET_ENV_SUBSTRINGS = (
    "PASSWORD",
    "PASSWD",
    "SECRET",
    "TOKEN",
    "API_KEY",
    "APIKEY",
    "PRIVATE_KEY",
    "CREDENTIAL",
    "ACCESS_KEY",
    "AUTH_KEY",
    "SESSION_KEY",
    "JWT",
    "COOKIE",
    "PASSPHRASE",
)

_SECRET_VALUE_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\bBearer\s+\S+"),
    re.compile(r"://[^/\s:@]+:[^/\s@]+@"),
)


def _validate_posix_path(path: object, label: str) -> str:
    if type(path) is not str or not path.startswith("/"):
        raise PlanError(f"{label} must be an absolute POSIX path")
    if len(path) > 512 or any(ord(ch) < 32 or ch in "$:\r\n\0" for ch in path):
        raise PlanError(f"{label} contains unsupported characters")
    parts = path.split("/")
    if ".." in parts or "." in parts:
        raise PlanError(f"{label} cannot contain relative path segments")
    if path != "/" and path.endswith("/"):
        raise PlanError(f"{label} must be a normalized path without trailing slash")
    if "//" in path:
        raise PlanError(f"{label} must not contain empty path segments")
    return path


def _matches_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    for prefix in prefixes:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def _contains_secret_path(path: str) -> bool:
    parts = [segment for segment in path.split("/") if segment]
    for segment in parts:
        lower = segment.lower()
        if lower in _SECRET_PATH_SEGMENTS or lower.startswith(".env."):
            return True
        if any(lower.endswith(ext) for ext in _SECRET_EXTENSIONS):
            return True
    return False


def validate_non_secret_env(items: tuple[tuple[str, str], ...]) -> dict[str, str]:
    """Validate companion service environment entries and refuse plaintext secrets or interpolation."""
    if type(items) is not tuple or len(items) > MAX_ENV_VARS:
        raise PlanError("Companion service environment must be a bounded tuple")
    result: dict[str, str] = {}
    for entry in items:
        if type(entry) is not tuple or len(entry) != 2:
            raise PlanError("Companion service environment entries must be (key, value) pairs")
        key, value = entry
        if type(key) is not str or not _ENV_KEY.fullmatch(key):
            raise PlanError("Companion service environment key is invalid")
        if type(value) is not str or len(value) > 4096 or any(ord(ch) < 32 for ch in value):
            raise PlanError("Companion service environment value is invalid")
        if "$" in value:
            raise PlanError("Companion service environment values forbid '$' Compose interpolation")
        if key in result:
            raise PlanError("Companion service environment contains duplicate keys")
        upper = key.upper()
        if any(marker in upper for marker in _SECRET_ENV_SUBSTRINGS):
            raise PlanError("Companion service refuses plaintext secret environment variables")
        if any(pattern.search(value) for pattern in _SECRET_VALUE_PATTERNS):
            raise PlanError("Companion service environment value resembles a plaintext secret")
        result[key] = value
    return result


@dataclass(frozen=True)
class VolumeMountSpec:
    """Named external persistent volume mount with mandatory authenticated volume custody."""

    name: str
    mount_path: str
    volume_record: bytes
    read_only: bool = False
    retention: str = "preserve-on-delete"

    def __post_init__(self) -> None:
        if type(self.name) is not str or not _NAME.fullmatch(self.name):
            raise PlanError("Volume mount requires an exact Compose volume name")
        path = _validate_posix_path(self.mount_path, "Volume mount_path")
        if path == "/" or _matches_prefix(path, _FORBIDDEN_TARGET_PREFIXES):
            raise PlanError("Volume mount_path targets a host-sensitive container path")
        if type(self.read_only) is not bool:
            raise PlanError("Volume mount read_only must be boolean")
        if self.retention not in _ALLOWED_RETENTION:
            raise PlanError("Volume mount retention policy is unsupported")
        if type(self.volume_record) is not bytes or not self.volume_record:
            raise PlanError("Volume mount requires canonical InspectVolume JSON bytes")
        parsed = decode(self.volume_record)
        if not isinstance(parsed, dict) or canonical(parsed) != self.volume_record:
            raise PlanError("Volume mount record must be canonical JSON bytes")
        if parsed.get("Name") != self.name:
            raise PlanError("Volume mount record name differs from VolumeMountSpec name")

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "mount_path": self.mount_path,
            "read_only": self.read_only,
            "retention": self.retention,
            "volume_record_sha256": digest(decode(self.volume_record)),
        }


def _check_config_source_path(candidate: str, label: str) -> None:
    if candidate == "/" or _matches_prefix(candidate, _FORBIDDEN_SOURCE_PREFIXES):
        raise PlanError(f"Config mount {label} targets a forbidden host root or system path")
    parts = [part for part in candidate.split("/") if part]
    if parts and parts[0] == "home" and len(parts) <= 2:
        raise PlanError(f"Config mount {label} cannot bind an entire home directory")
    if _contains_secret_path(candidate):
        raise PlanError("Config mount refuses .env, secret, key, credential, or socket paths")


def _validate_config_materialization(raw: object, *, source: str, root: str) -> dict[str, Any]:
    if type(raw) is not bytes or not raw:
        raise PlanError("Config mount requires canonical target-host materialization_record JSON bytes")
    parsed = decode(raw)
    if not isinstance(parsed, dict) or canonical(parsed) != raw:
        raise PlanError("Config mount materialization_record must be canonical JSON bytes")
    required = {
        "source_path",
        "real_path",
        "approved_root",
        "real_approved_root",
        "symlink_free",
        "sha256",
    }
    if set(parsed) != required:
        raise PlanError("Config mount materialization_record has missing or unsupported fields")
    if parsed["symlink_free"] is not True:
        raise PlanError("Config mount materialization_record must attest symlink_free=True")
    file_sha = parsed["sha256"]
    if type(file_sha) is not str or not re.fullmatch(r"[0-9a-f]{64}", file_sha):
        raise PlanError("Config mount materialization_record sha256 must be a 64-hex digest")
    real_root = _validate_posix_path(parsed["real_approved_root"], "Config mount real_approved_root")
    real_path = _validate_posix_path(parsed["real_path"], "Config mount real_path")
    _check_config_source_path(real_root, "real_approved_root")
    _check_config_source_path(real_path, "real_path")
    if not real_path.startswith(real_root + "/"):
        raise PlanError("Config mount real_path escapes real_approved_root")
    if (parsed["source_path"] != source
            or parsed["approved_root"] != root
            or real_root != root
            or real_path != source):
        raise PlanError("Config mount materialization_record real_path differs from symlink-free source_path")
    return parsed


@dataclass(frozen=True)
class ConfigMountSpec:
    """Read-only bind mount for rendered non-secret configuration inside an approved root."""

    source_path: str
    target_path: str
    approved_root: str
    materialization_record: bytes
    read_only: bool = True
    selinux_mode: str = "Z"

    def __post_init__(self) -> None:
        root = _validate_posix_path(self.approved_root, "Config mount approved_root")
        source = _validate_posix_path(self.source_path, "Config mount source_path")
        target = _validate_posix_path(self.target_path, "Config mount target_path")
        if self.read_only is not True:
            raise PlanError("Config mount must be strictly read-only")
        if self.selinux_mode not in _ALLOWED_SELINUX:
            raise PlanError("Config mount selinux_mode must be 'Z', 'z', or 'none'")
        _check_config_source_path(root, "approved_root")
        _check_config_source_path(source, "source_path")
        if not source.startswith(root + "/"):
            raise PlanError("Config mount source_path must be strictly inside approved_root")
        if target == "/" or _matches_prefix(target, _FORBIDDEN_TARGET_PREFIXES):
            raise PlanError("Config mount target_path targets a forbidden container system path")
        if _contains_secret_path(target):
            raise PlanError("Config mount refuses .env, secret, key, credential, or socket paths")
        _validate_config_materialization(self.materialization_record, source=source, root=root)

    def compose_entry(self) -> dict[str, Any]:
        bind_opts: dict[str, Any] = {"create_host_path": False}
        if self.selinux_mode in ("Z", "z"):
            bind_opts["selinux"] = self.selinux_mode
        return {
            "type": "bind",
            "source": self.source_path,
            "target": self.target_path,
            "read_only": True,
            "bind": bind_opts,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_path": self.source_path,
            "target_path": self.target_path,
            "approved_root": self.approved_root,
            "read_only": self.read_only,
            "selinux_mode": self.selinux_mode,
            "materialization_record_sha256": digest(decode(self.materialization_record)),
        }


@dataclass(frozen=True)
class CompanionServiceSpec:
    """Bounded companion container in the same Komodo Compose stack."""

    name: str
    image: str
    image_id: str
    cpu_millis: int
    memory_bytes: int
    depends_on: tuple[str, ...] = ()
    environment: tuple[tuple[str, str], ...] = ()
    volumes: tuple[VolumeMountSpec, ...] = ()
    config_mounts: tuple[ConfigMountSpec, ...] = ()

    def __post_init__(self) -> None:
        if type(self.name) is not str or not _NAME.fullmatch(self.name):
            raise PlanError("Companion service requires an exact Compose service name")
        if _IMAGE.fullmatch(self.image) is None and _DIGEST.fullmatch(self.image) is None:
            raise PlanError("Companion service requires an immutable @sha256 image reference")
        canonical_id = normalize_image_digest(self.image_id, label="Companion image_id")
        object.__setattr__(self, "image_id", canonical_id)
        if _DIGEST.fullmatch(self.image) and self.image != canonical_id:
            raise PlanError("Companion service digest image must match image_id")
        integer(self.cpu_millis, "companion CPU", minimum=100, maximum=64000)
        integer(self.memory_bytes, "companion memory", minimum=134217728, maximum=137438953472)
        if type(self.depends_on) is not tuple or len(self.depends_on) > MAX_COMPANION_SERVICES + 1:
            raise PlanError("Companion service depends_on must be a bounded tuple")
        seen_deps: set[str] = set()
        for dep in self.depends_on:
            if type(dep) is not str or not _NAME.fullmatch(dep) or dep == self.name or dep in seen_deps:
                raise PlanError("Companion service depends_on contains an invalid or duplicate entry")
            seen_deps.add(dep)
        validate_non_secret_env(self.environment)
        validate_service_mounts((), self.volumes, self.config_mounts)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "image": self.image,
            "image_id": self.image_id,
            "cpu_millis": self.cpu_millis,
            "memory_bytes": self.memory_bytes,
            "depends_on": list(self.depends_on),
            "environment": [[k, v] for k, v in self.environment],
            "volumes": [vol.as_dict() for vol in self.volumes],
            "config_mounts": [cm.as_dict() for cm in self.config_mounts],
        }


def _paths_overlap(first: str, second: str) -> bool:
    return first == second or first.startswith(second + "/") or second.startswith(first + "/")


def _config_mount_materialization(cm: ConfigMountSpec) -> tuple[str, str]:
    parsed = decode(cm.materialization_record)
    if (not isinstance(parsed, dict)
            or type(parsed.get("real_path")) is not str
            or type(parsed.get("sha256")) is not str):
        raise PlanError("Config mount materialization_record sha256 is unavailable")
    return parsed["real_path"], parsed["sha256"]


def validate_service_mounts(
    reserved_targets: tuple[str, ...],
    extra_volumes: tuple[VolumeMountSpec, ...],
    config_mounts: tuple[ConfigMountSpec, ...],
) -> None:
    """Validate bounded counts and non-overlapping mount paths for one service."""
    if type(extra_volumes) is not tuple or len(extra_volumes) > MAX_EXTRA_VOLUMES:
        raise PlanError("Service extra_volumes must be a bounded tuple")
    if type(config_mounts) is not tuple or len(config_mounts) > MAX_CONFIG_MOUNTS:
        raise PlanError("Service config_mounts must be a bounded tuple")
    targets: list[str] = list(reserved_targets)
    volume_names: set[str] = set()
    for vol in extra_volumes:
        if type(vol) is not VolumeMountSpec:
            raise PlanError("Service extra_volumes entries must be VolumeMountSpec instances")
        if any(_paths_overlap(vol.mount_path, existing) for existing in targets):
            raise PlanError("Service mount paths must be distinct and non-overlapping")
        if vol.name in volume_names:
            raise PlanError("Service extra volume names must be distinct")
        targets.append(vol.mount_path)
        volume_names.add(vol.name)
    seen_source_hashes: dict[str, str] = {}
    for cm in config_mounts:
        if type(cm) is not ConfigMountSpec:
            raise PlanError("Service config_mounts entries must be ConfigMountSpec instances")
        if any(_paths_overlap(cm.target_path, existing) for existing in targets):
            raise PlanError("Service mount paths must be distinct and non-overlapping")
        real_path, file_sha = _config_mount_materialization(cm)
        for source_key in (cm.source_path, real_path):
            prior_sha = seen_source_hashes.get(source_key)
            if prior_sha is not None and prior_sha != file_sha:
                raise PlanError(
                    "Shared config mount source paths must declare identical materialization sha256 hashes"
                )
            seen_source_hashes[source_key] = file_sha
        targets.append(cm.target_path)


def validate_shared_config_mounts(
    service_config_mounts: Mapping[str, tuple[ConfigMountSpec, ...]],
) -> None:
    """Reject private SELinux ':Z' and conflicting content hashes on shared config sources."""
    seen_source_hashes: dict[str, str] = {}
    entries: list[tuple[str, list[tuple[ConfigMountSpec, str]]]] = []
    for svc_name, mounts in service_config_mounts.items():
        svc_entries: list[tuple[ConfigMountSpec, str]] = []
        for cm in mounts:
            real_path, file_sha = _config_mount_materialization(cm)
            for source_key in (cm.source_path, real_path):
                prior_sha = seen_source_hashes.get(source_key)
                if prior_sha is not None and prior_sha != file_sha:
                    raise PlanError(
                        "Shared config mount source paths must declare identical materialization sha256 hashes"
                    )
                seen_source_hashes[source_key] = file_sha
            svc_entries.append((cm, real_path))
        entries.append((svc_name, svc_entries))
    for idx, (_svc_a, mounts_a) in enumerate(entries):
        for _svc_b, mounts_b in entries[idx + 1:]:
            for cm_a, real_a in mounts_a:
                for cm_b, real_b in mounts_b:
                    if (
                        _paths_overlap(cm_a.source_path, cm_b.source_path)
                        or _paths_overlap(real_a, real_b)
                    ) and (cm_a.selinux_mode == "Z" or cm_b.selinux_mode == "Z"):
                        raise PlanError(
                            "Shared or overlapping config mount sources across services "
                            "require shared selinux_mode 'z' or 'none'"
                        )


def validate_companion_dag(
    primary_service: str,
    companions: tuple[CompanionServiceSpec, ...],
) -> None:
    """Validate bounded companion count, distinct names, valid targets, and acyclic DAG."""
    if type(companions) is not tuple or len(companions) > MAX_COMPANION_SERVICES:
        raise PlanError(f"Komodo stack allows at most {MAX_COMPANION_SERVICES} companion services")
    names = {primary_service}
    graph: dict[str, tuple[str, ...]] = {primary_service: ()}
    for comp in companions:
        if type(comp) is not CompanionServiceSpec:
            raise PlanError("Komodo stack companion_services entries must be CompanionServiceSpec")
        if comp.name in names:
            raise PlanError("Komodo stack service names must be unique")
        names.add(comp.name)
        graph[comp.name] = comp.depends_on

    for deps in graph.values():
        for dep in deps:
            if dep not in names:
                raise PlanError("Komodo stack companion depends_on references an undeclared service")

    # 3-color DFS cycle detection (0=unvisited, 1=visiting, 2=visited).
    state: dict[str, int] = {name: 0 for name in graph}

    def visit(node: str) -> None:
        state[node] = 1
        for dep in graph[node]:
            if state[dep] == 1:
                raise PlanError("Komodo stack companion depends_on contains a dependency cycle")
            if state[dep] == 0:
                visit(dep)
        state[node] = 2

    for node in sorted(graph):
        if state[node] == 0:
            visit(node)


def compose_volume_key(volume_name: str, existing_keys: set[str]) -> str:
    """Derive a deterministic non-colliding Compose top-level volume key."""
    if volume_name not in existing_keys:
        return volume_name
    candidate = f"extra_{volume_name}"
    if candidate not in existing_keys:
        return candidate
    index = 1
    while f"extra_{index}_{volume_name}" in existing_keys:
        index += 1
    return f"extra_{index}_{volume_name}"


def expected_volume_map(
    base: tuple[tuple[str, bytes], ...],
    extras: tuple[VolumeMountSpec, ...],
) -> dict[str, tuple[str, str, bool]]:
    expected: dict[str, tuple[str, str, bool]] = {}
    for target, raw in base:
        parsed = decode(raw)
        if not isinstance(parsed, dict):
            raise PlanError("Komodo volume record must be an object")
        expected[target] = (str(parsed["Name"]), str(parsed["Mountpoint"]), False)
    for vol in extras:
        parsed_extra = decode(vol.volume_record)
        if not isinstance(parsed_extra, dict) or type(parsed_extra.get("Mountpoint")) is not str:
            raise PlanError("Komodo extra volume record requires an exact Mountpoint")
        expected[vol.mount_path] = (vol.name, parsed_extra["Mountpoint"], vol.read_only)
    return expected


def service_config_revision(config_mounts: tuple[ConfigMountSpec, ...]) -> str | None:
    """Return a deterministic SHA-256 config revision for a service's config mounts, or None."""
    if not config_mounts:
        return None
    entries: list[dict[str, str]] = []
    for cm in sorted(config_mounts, key=lambda item: item.target_path):
        parsed = decode(cm.materialization_record)
        if not isinstance(parsed, dict) or type(parsed.get("sha256")) is not str:
            raise PlanError("Config mount materialization_record sha256 is unavailable")
        entries.append({
            "source_path": cm.source_path,
            "target_path": cm.target_path,
            "sha256": parsed["sha256"],
        })
    return digest(entries)


def verify_docker_service_container(
    value: dict[str, Any],
    *,
    image: dict[str, Any],
    expected_image: str,
    expected_image_id: str,
    expected_cpu_millis: int,
    expected_memory_bytes: int,
    expected_owner: str,
    expected_project: str,
    expected_service: str,
    expected_volumes: dict[str, tuple[str, str, bool]],
    expected_config_mounts: dict[str, tuple[str, str]],
    expected_config_revision: str | None = None,
    expected_extra_env: dict[str, str] | None = None,
    trusted_systemd: bool = False,
    ready: bool = True,
) -> None:
    """Verify legacy Docker Engine container readback for a single stack service."""
    if (not isinstance(value, dict) or any(
        not isinstance(value.get(key), dict) for key in ("State", "Config", "HostConfig")
    )):
        raise PlanError("Komodo current container inspection is incomplete")
    state, config, host = (value.get(key) or {} for key in ("State", "Config", "HostConfig"))
    labels = config.get("Labels") or {}
    allowed_caps: tuple[object, ...] = (
        (["SYS_ADMIN"], ["CAP_SYS_ADMIN"]) if trusted_systemd else (None, [])
    )
    if (not value.get("Id") or value.get("Image") != expected_image_id
            or config.get("Image") != expected_image
            or ready and (state.get("Running") is not True or state.get("Status") != "running")
            or ready and (type(state.get("Pid")) is not int or state["Pid"] <= 0
                          or not state.get("StartedAt"))
            or any(state.get(key) is not False for key in ("Paused", "Restarting", "Dead"))
            or labels.get("fleet-manager.owner") != expected_owner
            or labels.get("com.docker.compose.project") != expected_project
            or labels.get("com.docker.compose.service") != expected_service
            or (expected_config_revision is not None
                and labels.get(CONFIG_REVISION_LABEL) != expected_config_revision)
            or host.get("Privileged") is not False
            or host.get("RestartPolicy") != {"Name": "unless-stopped", "MaximumRetryCount": 0}
            or host.get("Memory") != expected_memory_bytes
            or host.get("MemorySwap") != expected_memory_bytes
            or host.get("CapAdd") not in allowed_caps
            or host.get("PidMode", "") != "" or host.get("PortBindings") not in (None, {})
            or host.get("NetworkMode") != expected_project + "_default"
            or host.get("NanoCpus") != expected_cpu_millis * 1000000):
        raise PlanError("Komodo current container does not satisfy the selected workload")
    image_config = image.get("Config")
    if not isinstance(image_config, dict):
        raise PlanError("Komodo selected image configuration is unavailable")

    def environment(items: object) -> dict[str, str]:
        result: dict[str, str] = {}
        if not isinstance(items, list):
            raise PlanError("Komodo current image environment is unavailable")
        for item in items:
            if not isinstance(item, str):
                raise PlanError("Komodo current image environment is unavailable")
            key, separator, item_value = item.partition("=")
            if not separator or key in result:
                raise PlanError("Komodo current image environment is ambiguous")
            result[key] = item_value
        return result

    expected_environment = environment(image_config.get("Env") or [])
    if trusted_systemd:
        expected_environment["container"] = "docker"
    if expected_extra_env:
        expected_environment.update(expected_extra_env)
    if (environment(config.get("Env") or []) != expected_environment
            or any((config.get(key) or []) != (image_config.get(key) or [])
                   for key in ("Cmd", "Entrypoint"))
            or config.get("User", "") != image_config.get("User", "")
            or config.get("Tty") is not trusted_systemd):
        raise PlanError("Komodo current container command or image configuration changed")
    tmpfs = host.get("Tmpfs") or {}
    if not trusted_systemd:
        if tmpfs:
            raise PlanError("Komodo current workload has unselected volatile storage")
    else:
        if set(tmpfs) != {"/run", "/run/lock"}:
            raise PlanError("Komodo trusted systemd volatile storage is incomplete")
        for path, size in (("/run", 268435456), ("/run/lock", 67108864)):
            options = set(tmpfs[path].split(","))
            sizes = {f"size={size}", f"size={size // 1048576}m"}
            if (len(options & sizes) != 1 or not {"exec", "nosuid"} <= options
                    or options - sizes - {"rw", "exec", "nosuid"}):
                raise PlanError("Komodo trusted systemd volatile storage differs from selection")
    found_volumes: dict[str, tuple[str, str, bool]] = {}
    found_configs: dict[str, str] = {}
    seen: set[object] = set()
    for mount in value.get("Mounts", []):
        destination = mount.get("Destination")
        if destination in seen:
            raise PlanError("Komodo current workload mounts are ambiguous")
        seen.add(destination)
        if mount.get("Type") == "tmpfs" and trusted_systemd and destination in ("/run", "/run/lock"):
            continue
        if destination in expected_volumes:
            vol_name, vol_source, vol_ro = expected_volumes[destination]
            if (destination in found_volumes or mount.get("Type") != "volume"
                    or mount.get("Name") != vol_name or mount.get("RW") is not (not vol_ro)
                    or mount.get("Source") != vol_source):
                raise PlanError("Komodo current workload storage differs from original volumes")
            found_volumes[destination] = (vol_name, vol_source, vol_ro)
        elif destination in expected_config_mounts:
            cfg_source, cfg_selinux = expected_config_mounts[destination]
            if (destination in found_configs or mount.get("Type") != "bind"
                    or mount.get("RW") is not False or mount.get("Source") != cfg_source):
                raise PlanError("Komodo current workload config mount differs from selection")
            if not mount_matches_selinux_mode(mount, cfg_selinux):
                raise PlanError("Komodo current workload config mount lacks required SELinux label")
            found_configs[destination] = cfg_source
        else:
            raise PlanError("Komodo current workload storage differs from original volumes")
    if found_volumes != expected_volumes:
        raise PlanError("Komodo current workload persistent storage is incomplete")
    if set(found_configs) != set(expected_config_mounts):
        raise PlanError("Komodo current workload config mounts are incomplete")


def verify_stack_service_container(
    value: dict[str, Any],
    *,
    runtime_engine: str,
    podman_socket: str | None,
    service: str,
    image: dict[str, Any],
    expected_image: str,
    expected_image_id: str,
    expected_cpu_millis: int,
    expected_memory_bytes: int,
    expected_owner: str,
    expected_project: str,
    expected_volumes: dict[str, tuple[str, str, bool]],
    expected_config_mounts: dict[str, tuple[str, str]],
    expected_config_revision: str | None = None,
    expected_extra_env: dict[str, str] | None = None,
    periphery: dict[str, Any] | None = None,
    trusted_systemd: bool = False,
    ready: bool = True,
) -> None:
    """Dispatch single-service readback verification to Podman or Docker verifier."""
    if runtime_engine == "podman":
        if podman_socket is None:
            raise PlanError("Komodo Podman workload requires explicit rootless podman_socket evidence")
        verify_podman_periphery_readback(
            value,
            image=image,
            expected_image=expected_image,
            expected_image_id=expected_image_id,
            expected_cpu_millis=expected_cpu_millis,
            expected_memory_bytes=expected_memory_bytes,
            expected_owner=expected_owner,
            expected_project=expected_project,
            expected_service=service,
            expected_volumes=expected_volumes,
            podman_socket=podman_socket,
            expected_config_mounts=expected_config_mounts,
            expected_config_revision=expected_config_revision,
            expected_extra_env=expected_extra_env,
            periphery=periphery,
            trusted_systemd=trusted_systemd,
            ready=ready,
        )
        return
    verify_docker_service_container(
        value,
        image=image,
        expected_image=expected_image,
        expected_image_id=expected_image_id,
        expected_cpu_millis=expected_cpu_millis,
        expected_memory_bytes=expected_memory_bytes,
        expected_owner=expected_owner,
        expected_project=expected_project,
        expected_service=service,
        expected_volumes=expected_volumes,
        expected_config_mounts=expected_config_mounts,
        expected_config_revision=expected_config_revision,
        expected_extra_env=expected_extra_env,
        trusted_systemd=trusted_systemd,
        ready=ready,
    )


def build_stack_compose(
    *,
    primary_role: str,
    primary_image: str,
    primary_cpu_millis: int,
    primary_memory_bytes: int,
    resource: str,
    home_volume_name: str,
    workspace_volume_name: str,
    trusted_systemd: bool,
    extra_volumes: tuple[VolumeMountSpec, ...],
    config_mounts: tuple[ConfigMountSpec, ...],
    companion_services: tuple[CompanionServiceSpec, ...],
) -> dict[str, Any]:
    """Build deterministic Komodo Compose document for the primary and companion services."""
    top_volumes: dict[str, dict[str, Any]] = {
        "home": {"external": True, "name": home_volume_name},
        "workspace": {"external": True, "name": workspace_volume_name},
    }
    name_to_key: dict[str, str] = {
        home_volume_name: "home",
        workspace_volume_name: "workspace",
    }

    def register_volume(vol: VolumeMountSpec) -> dict[str, Any]:
        key = name_to_key.get(vol.name)
        if key is None:
            key = compose_volume_key(vol.name, set(top_volumes))
            top_volumes[key] = {"external": True, "name": vol.name}
            name_to_key[vol.name] = key
        entry: dict[str, Any] = {"type": "volume", "source": key, "target": vol.mount_path}
        if vol.read_only:
            entry["read_only"] = True
        return entry

    primary_volumes: list[dict[str, Any]] = [
        {"type": "volume", "source": "home", "target": "/home/vscode"},
        {"type": "volume", "source": "workspace", "target": "/workspaces"},
        *(register_volume(vol) for vol in extra_volumes),
        *(cm.compose_entry() for cm in config_mounts),
    ]
    primary_labels: dict[str, str] = {"fleet-manager.owner": resource}
    primary_config_revision = service_config_revision(config_mounts)
    if primary_config_revision is not None:
        primary_labels[CONFIG_REVISION_LABEL] = primary_config_revision
    service: dict[str, Any] = {
        "image": primary_image,
        "pull_policy": "never",
        "restart": "unless-stopped",
        "cpus": primary_cpu_millis / 1000,
        "mem_limit": primary_memory_bytes,
        "memswap_limit": primary_memory_bytes,
        "volumes": primary_volumes,
        "labels": primary_labels,
    }
    if trusted_systemd:
        service.update(
            cap_add=["SYS_ADMIN"],
            tty=True,
            environment={"container": "docker"},
            tmpfs=[
                "/run:rw,exec,nosuid,size=256m",
                "/run/lock:rw,exec,nosuid,size=64m",
            ],
        )
    services: dict[str, dict[str, Any]] = {primary_role: service}
    for comp in companion_services:
        comp_labels: dict[str, str] = {"fleet-manager.owner": resource}
        comp_config_revision = service_config_revision(comp.config_mounts)
        if comp_config_revision is not None:
            comp_labels[CONFIG_REVISION_LABEL] = comp_config_revision
        comp_entry: dict[str, Any] = {
            "image": comp.image,
            "pull_policy": "never",
            "restart": "unless-stopped",
            "cpus": comp.cpu_millis / 1000,
            "mem_limit": comp.memory_bytes,
            "memswap_limit": comp.memory_bytes,
            "labels": comp_labels,
        }
        if comp.depends_on:
            comp_entry["depends_on"] = list(comp.depends_on)
        if comp.environment:
            comp_entry["environment"] = dict(comp.environment)
        comp_mounts = [
            *(register_volume(vol) for vol in comp.volumes),
            *(cm.compose_entry() for cm in comp.config_mounts),
        ]
        if comp_mounts:
            comp_entry["volumes"] = comp_mounts
        services[comp.name] = comp_entry
    return {"services": services, "volumes": top_volumes}


def validate_incumbent_compose(compose_obj: object, expected: dict[str, Any]) -> None:
    """Validate an incumbent Compose document against selected structure (allowing immutable image/config updates)."""
    if not isinstance(compose_obj, dict):
        raise PlanError("Komodo incumbent configuration or storage differs from selection")
    raw_services = compose_obj.get("services")
    if not isinstance(raw_services, dict):
        raise PlanError("Komodo incumbent configuration or storage differs from selection")
    for svc_name in expected["services"]:
        svc_entry = raw_services.get(svc_name)
        old_image = svc_entry.get("image") if isinstance(svc_entry, dict) else None
        if (not isinstance(old_image, str)
                or not (_IMAGE.fullmatch(old_image) or _DIGEST.fullmatch(old_image))):
            raise PlanError("Komodo incumbent image is not immutable")
        expected["services"][svc_name]["image"] = old_image
        expected_labels = expected["services"][svc_name]["labels"]
        if CONFIG_REVISION_LABEL in expected_labels:
            old_labels = svc_entry.get("labels") if isinstance(svc_entry, dict) else None
            if not isinstance(old_labels, dict):
                raise PlanError("Komodo incumbent configuration or storage differs from selection")
            if CONFIG_REVISION_LABEL in old_labels:
                old_rev = old_labels[CONFIG_REVISION_LABEL]
                if not isinstance(old_rev, str) or not _CONFIG_REVISION.fullmatch(old_rev):
                    raise PlanError("Komodo incumbent config revision is invalid")
                expected_labels[CONFIG_REVISION_LABEL] = old_rev
            else:
                del expected_labels[CONFIG_REVISION_LABEL]
    if compose_obj != expected:
        raise PlanError("Komodo incumbent configuration or storage differs from selection")


def parse_stack_services(
    services: object,
    *,
    stack_id: str,
    expected_services: set[str],
    require_all_present: bool,
) -> dict[str, bool]:
    """Validate ListStackServices items and report whether each declared service has a live container."""
    if not isinstance(services, list):
        raise PlanError("Komodo Stack service set differs from admitted workload")
    result: dict[str, bool] = {}
    for item in services:
        if not isinstance(item, dict) or item.get("stack_id") != stack_id:
            raise PlanError("Komodo Stack service set differs from admitted workload")
        name = item.get("service")
        if type(name) is not str or name in result or name not in expected_services:
            raise PlanError("Komodo Stack service set differs from admitted workload")
        if "container" not in item:
            has_container = True
        else:
            container = item["container"]
            if container is None:
                has_container = False
            elif isinstance(container, dict):
                has_container = bool(container) and not (
                    ("id" in container or "name" in container)
                    and not container.get("id")
                    and not container.get("name")
                )
            else:
                raise PlanError("Komodo Stack service set differs from admitted workload")
        result[name] = has_container
    if require_all_present and (set(result) != expected_services or not all(result.values())):
        raise PlanError("Komodo Stack service set differs from admitted workload")
    return result


def extract_incumbent_companion_config(
    prev_services: dict[str, Any], companion_name: str,
) -> tuple[str, str | None]:
    """Extract and validate an incumbent companion service's image and optional config revision."""
    prev_svc = prev_services.get(companion_name)
    if not isinstance(prev_svc, dict):
        raise PlanError("Komodo incumbent companion configuration is unavailable")
    prev_image = prev_svc.get("image")
    prev_labels = prev_svc.get("labels")
    if not isinstance(prev_image, str) or not isinstance(prev_labels, dict):
        raise PlanError("Komodo incumbent companion configuration is unavailable")
    prev_config_revision = prev_labels.get(CONFIG_REVISION_LABEL)
    if prev_config_revision is not None and type(prev_config_revision) is not str:
        raise PlanError("Komodo incumbent companion config revision is invalid")
    return prev_image, prev_config_revision


def _network_attachment_keys(container: dict[str, Any]) -> tuple[tuple[str, str], ...] | None:
    """Extract sorted (network_name, network_id) attachments from NetworkSettings.Networks."""
    settings = container.get("NetworkSettings")
    if settings is None:
        return None
    if not isinstance(settings, dict):
        return (("__invalid__", ""),)
    networks = settings.get("Networks")
    if networks is None:
        return None
    if not isinstance(networks, dict):
        return (("__invalid__", ""),)
    return tuple(
        sorted(
            (str(name), str(entry.get("NetworkID", "")) if isinstance(entry, dict) else "__invalid__")
            for name, entry in networks.items()
        )
    )


def assert_container_unchanged(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    fingerprint: Callable[[dict[str, Any]], str],
) -> None:
    """Assert a container did not mutate, switch networks, or restart between two readback inspections."""
    if (fingerprint(after) != fingerprint(before)
            or _network_attachment_keys(after) != _network_attachment_keys(before)
            or any(after.get("State", {}).get(key) != before["State"].get(key)
                   for key in ("Running", "Status", "Paused", "Restarting",
                               "Dead", "Pid", "StartedAt"))):
        raise PlanError("Komodo current container changed during readback")


__all__ = [
    "CONFIG_REVISION_LABEL",
    "MAX_COMPANION_SERVICES",
    "MAX_CONFIG_MOUNTS",
    "MAX_EXTRA_VOLUMES",
    "CompanionServiceSpec",
    "ConfigMountSpec",
    "VolumeMountSpec",
    "assert_container_unchanged",
    "build_stack_compose",
    "compose_volume_key",
    "expected_volume_map",
    "extract_incumbent_companion_config",
    "parse_stack_services",
    "service_config_revision",
    "validate_companion_dag",
    "validate_incumbent_compose",
    "validate_non_secret_env",
    "validate_service_mounts",
    "validate_shared_config_mounts",
    "verify_docker_service_container",
    "verify_stack_service_container",
]
