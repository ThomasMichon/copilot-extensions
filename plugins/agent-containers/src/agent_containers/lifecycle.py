"""Docker dev-container discovery and lifecycle.

Wraps ``docker`` CLI calls. Targets the Docker Desktop WSL2 backend, so
``docker exec`` reaches containers uniformly from Windows or WSL.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, cast

from agent_procutil import no_window_flags

from .config import (
    FLEET_LABEL,
    RESTRICTED_PROFILE,
    SECURITY_GID_LABEL,
    SECURITY_HOME_LABEL,
    SECURITY_IMAGE_ID_LABEL,
    SECURITY_POLICY_LABEL,
    SECURITY_PROFILE_LABEL,
    SECURITY_UID_LABEL,
    TRUSTED_PROFILE,
    ContainersConfig,
    FleetConfig,
    is_sensitive_environment_name,
)

log = logging.getLogger("agent-containers")

# Container states docker reports; we treat "running" as ready and
# "exited"/"created" as startable.
RUNNING = "running"
STARTABLE_STATES = {"exited", "created", "paused"}
_SAFE_DOCKER_TARGET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_EXEC_OPTIONS_WITH_VALUE = {
    "-e",
    "--env",
    "--env-file",
    "-u",
    "--user",
    "-w",
    "--workdir",
    "--detach-keys",
}


class ContainerNotFoundError(RuntimeError):
    """Docker explicitly confirmed absence of the requested inspect target."""


def _creation_flags() -> int:
    return no_window_flags()


def _drivers() -> Any:
    from . import runtime_drivers  # lazy: optional external-runtime seam
    return runtime_drivers


def _docker(args: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    """Run a docker CLI command, returning the CompletedProcess."""
    operation = _docker_operation_label(args)
    if args and args[0] in {"exec", "cp"}:  # driver-owned members leave Docker here
        if (routed := _drivers().run_routed(["docker", *args], timeout=timeout)) is not None:
            return cast(subprocess.CompletedProcess[str], routed)
    if args and args[0] in {"start", "stop", "unpause", "rm"}:
        from .config import load_config
        from .lifecycle_ownership import pin_lifecycle_command

        args = pin_lifecycle_command(args, load_config(strict=True), inspect_container)
    try:
        return subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError:
        raise RuntimeError("docker CLI not found on PATH") from None
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"{operation} timed out after {timeout:.0f}s"
        ) from exc


def _docker_operation_label(args: list[str]) -> str:
    """Return a minimal timeout label without environment/command payloads."""
    if not args:
        return "docker operation"
    verb = args[0]
    target = None
    if verb == "exec":
        index = 1
        while index < len(args):
            value = args[index]
            if value in _EXEC_OPTIONS_WITH_VALUE:
                index += 2
                continue
            if value.startswith("-"):
                index += 1
                continue
            target = value
            break
    elif verb in {"inspect", "start", "stop", "unpause", "rm"} and len(args) > 1:
        target = args[-1]
    safe_verb = verb if re.fullmatch(r"[a-z][a-z0-9-]*", verb) else "operation"
    label = f"docker {safe_verb}"
    if target and _SAFE_DOCKER_TARGET_RE.fullmatch(target):
        label += f" {target}"
    return label


def _check_docker() -> None:
    """Raise a helpful error if the docker daemon is unreachable."""
    res = _docker(["version", "--format", "{{.Server.Version}}"], timeout=15)
    if res.returncode != 0:
        raise RuntimeError(
            "Docker daemon not reachable. Is Docker Desktop running? "
            f"({res.stderr.strip()})"
        )


@dataclass
class DockerContainerInfo:
    """Summary of a Docker container relevant to the fleet."""

    name: str
    container_id: str
    image: str
    state: str  # running | exited | created | paused | ...
    status: str  # human-readable, e.g. "Up 3 minutes"
    labels: dict[str, str] = field(default_factory=dict)
    fleet: str | None = None
    local_folder: str | None = None  # devcontainer.local_folder, if present
    security_profile: str = TRUSTED_PROFILE
    security_policy: str | None = None
    security_image_id: str | None = None
    # External runtime driver owning this member (None: Docker).
    driver: str | None = None
    driver_repo: str | None = None

    @property
    def is_running(self) -> bool:
        return self.state == RUNNING

    @property
    def repo(self) -> str:
        """Best-effort repo name from labels / local folder."""
        if self.driver_repo:
            return self.driver_repo
        if self.local_folder:
            return self.local_folder.replace("\\", "/").rstrip("/").split("/")[-1]
        return self.fleet or ""


def _parse_labels(label_str: str) -> dict[str, str]:
    """Parse docker's comma-joined ``k=v`` label string."""
    labels: dict[str, str] = {}
    if not label_str:
        return labels
    for pair in label_str.split(","):
        if "=" in pair:
            k, v = pair.split("=", 1)
            labels[k.strip()] = v.strip()
    return labels


def _is_fleet_member(labels: dict[str, str], image: str, config: ContainersConfig) -> bool:
    """Decide whether a container belongs to the managed fleet.

    Preference order:
    1. Our own ``agent-containers.fleet`` label (set at ``up`` time).
    2. A ``devcontainer.local_folder`` label (VS Code / devcontainer CLI).
    3. Image-name prefix fallback (manually-built containers).
    """
    if FLEET_LABEL in labels:
        return True
    if "devcontainer.local_folder" in labels:
        return True
    return any(image.startswith(p) for p in config.image_prefixes)


# Tab-separated docker ps template. NOTE: `--format '{{json .}}'` is avoided
# because it is pathologically slow on Docker Desktop (tens of seconds vs.
# milliseconds for an explicit template). Order must match _PS_FIELDS.
_PS_FORMAT = (
    '{{.Names}}\t{{.ID}}\t{{.Image}}\t{{.State}}\t{{.Status}}\t{{.Labels}}'
    f'\t{{{{.Label "{SECURITY_PROFILE_LABEL}"}}}}'
    f'\t{{{{.Label "{SECURITY_POLICY_LABEL}"}}}}'
    f'\t{{{{.Label "{SECURITY_IMAGE_ID_LABEL}"}}}}'
)
_PS_FIELD_COUNT = 6


def _row_to_info(
    line: str, config: ContainersConfig
) -> DockerContainerInfo | None:
    """Parse one tab-separated ``docker ps`` row into a DockerContainerInfo.

    Returns None for malformed rows or containers that are not fleet members.
    """
    parts = line.rstrip("\n").split("\t")
    if len(parts) < _PS_FIELD_COUNT:
        return None
    name, cid, image, state, status, label_str = parts[:_PS_FIELD_COUNT]
    profile = parts[6] if len(parts) > 6 and parts[6] else "unknown"
    policy = parts[7] if len(parts) > 7 and parts[7] else None
    image_id = parts[8] if len(parts) > 8 and parts[8] else None
    labels = _parse_labels(label_str)
    if not _is_fleet_member(labels, image, config):
        return None
    return DockerContainerInfo(
        name=name,
        container_id=cid,
        image=image,
        state=state.lower(),
        status=status,
        labels=labels,
        fleet=labels.get(FLEET_LABEL),
        local_folder=labels.get("devcontainer.local_folder"),
        security_profile=profile,
        security_policy=policy,
        security_image_id=image_id,
    )


def list_containers(
    config: ContainersConfig, all_containers: bool = True
) -> list[DockerContainerInfo]:
    """List fleet-relevant containers via ``docker ps`` (including stopped).

    Runtime-driver members are appended; Docker is optional when only driver
    fleets are configured or Docker is absent with no explicit Docker fleets.
    """
    args = ["ps", "--no-trunc", "--format", _PS_FORMAT]
    if all_containers:
        args.insert(1, "-a")

    containers: list[DockerContainerInfo] = []
    fleets = (getattr(config, "fleets", None) or {}).values()  # tolerate bare inventory configs
    driver_fleets = [f for f in fleets if getattr(f, "driver", None)]
    loaded = sys.modules.get(f"{__package__}.runtime_drivers")  # routing exists only once loaded
    if loaded and getattr(config, "fleets", None) is not None:
        loaded.reconcile(config)  # before any early exit: a reload may retire drivers
    try:
        res = _docker(args)
        if res.returncode != 0:
            raise RuntimeError(
                f"docker ps failed: {res.stderr.strip()} "
                "Check that the Docker daemon is running and accessible."
            )
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            info = _row_to_info(line, config)
            if info is not None:
                containers.append(info)
    except RuntimeError as exc:
        checker: Any = None
        try:
            from ._docker_availability import allow_docker_unavailable as checker
        except ImportError:
            pass
        has_docker = _drivers().has_docker_fleets(config) if driver_fleets else True
        if checker is None and (not driver_fleets or has_docker):
            raise
        if checker is not None and not checker(config, bool(driver_fleets), has_docker, exc):
            raise
        log.debug("Docker unavailable; skipping Docker inventory (%s)", exc)
    if driver_fleets:
        containers = _drivers().merge_driver_members(config, containers, all_containers)
    return containers


def get_container(config: ContainersConfig, name: str) -> DockerContainerInfo | None:
    """Return info for a single container by name, or None."""
    for c in list_containers(config):
        if c.name == name:
            return c
    return None


def _resolve_member_info(config: ContainersConfig, name: str) -> DockerContainerInfo | None:
    """Resolve one container's info independently of fleet-membership
    discovery filtering.

    ``get_container`` (via ``list_containers``/``_is_fleet_member``) drops
    ANY container with no fleet/devcontainer label and no matching image
    prefix -- including one that still carries a real restricted
    security-profile label (e.g. an unlabeled/legacy member). The
    single-container ``stop``/``remove`` commands must never let that
    filtering silently reclassify a restricted container as "no info,
    assume safe to destroy bare": fall back to a raw ``docker inspect``
    (bypassing the fleet-membership filter entirely) before giving up.

    Returns ``None`` only when the container genuinely does not exist.
    Any OTHER inspection failure (timeout, invalid JSON) propagates as a
    ``RuntimeError`` -- it must never be swallowed into a silent "no info,
    fall back to bare stop/remove", which would convert an inspection
    outage into an unrescued destructive action.
    """
    info = get_container(config, name)
    if info is not None:
        return info
    doc = inspect_container(name)
    state = ((doc.get("State") or {}).get("Status") or "").lower()
    container_cfg = doc.get("Config") or {}
    labels = container_cfg.get("Labels") or {}
    raw_name = (doc.get("Name") or "").lstrip("/")
    return DockerContainerInfo(
        name=raw_name or name,
        container_id=doc.get("Id", ""),
        image=container_cfg.get("Image", ""),
        state=state,
        status=state,
        labels=labels,
        fleet=labels.get(FLEET_LABEL),
        local_folder=labels.get("devcontainer.local_folder"),
        # Match _row_to_info's own default for a missing/empty label --
        # "unknown", never TRUSTED_PROFILE. Defaulting to trusted here
        # would let a discovery-filtered container whose fleet has since
        # relaxed to trusted skip the unsupported-migration-path
        # deferral and fall through to a bare destructive call.
        security_profile=labels.get(SECURITY_PROFILE_LABEL) or "unknown",
        security_policy=labels.get(SECURITY_POLICY_LABEL),
        security_image_id=labels.get(SECURITY_IMAGE_ID_LABEL),
    )


def _resolve_member_fleet(config: ContainersConfig, info: DockerContainerInfo) -> FleetConfig | None:
    """Resolve the configured fleet a member belongs to.

    Matches both an explicit ``agent-containers.fleet`` label AND the
    configured name-prefix convention ``_fleet_members`` (fleet.py) uses
    for fleet-wide operations -- a single-container command must recognize
    the exact same membership a fleet-wide ``down``/``rm`` would, or an
    unlabeled/image-prefix-discovered member (``fleet=None``) can silently
    bypass its fleet's restricted-ness.

    An EXPLICIT fleet label that doesn't resolve in the current config is
    treated as "no match" -- it is never inferred by name prefix instead.
    Fleet-wide operations treat a foreign/unresolved label as a conflict to
    defer (``fleet.py`` ``c.fleet and c.fleet != fleet_name``), never as
    "try a different fleet by prefix"; prefix inference only applies when
    there is no explicit label to honor in the first place.
    """
    if info.fleet:
        return config.fleets.get(info.fleet)
    for fleet_name, fleet in config.fleets.items():
        prefix = fleet.prefix(fleet_name)
        if prefix and info.name.startswith(f"{prefix}-"):
            return fleet
    return None


def inspect_state(name: str) -> str | None:
    """Return the container's state string, or None if it does not exist."""
    if (routed := _drivers().dispatch(name, "state"))[0]:
        return cast(str | None, routed[1])
    res = _docker(["inspect", "-f", "{{.State.Status}}", name])
    if res.returncode != 0:
        return None
    return res.stdout.strip().lower() or None


def _parse_size(value: str) -> int:
    """Parse Docker-style byte sizes (for example 512m, 4g)."""
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?b?)?\s*", value.lower())
    if not match:
        raise ValueError(f"invalid size: {value}")
    amount = float(match.group(1))
    unit = (match.group(2) or "").rstrip("b")
    scale = {
        "": 1,
        "k": 1024,
        "m": 1024**2,
        "g": 1024**3,
        "t": 1024**4,
    }[unit]
    return int(amount * scale)


def inspect_container(name: str) -> dict[str, Any]:
    """Return one container's Docker inspect document."""
    if (routed := _drivers().dispatch(name, "inspect"))[0]:
        return cast(dict[str, Any], routed[1])
    res = _docker(["inspect", name], timeout=30)
    if res.returncode != 0:
        detail = (res.stderr.strip() or res.stdout.strip())
        prefixes = (
            "error: no such object: ",
            "error: no such container: ",
            "error response from daemon: no such container: ",
        )
        if any(detail.lower().startswith(prefix) and detail[len(prefix):] == name
               for prefix in prefixes):
            raise ContainerNotFoundError(f"docker inspect {name} failed: {detail}")
        raise RuntimeError(
            f"docker inspect {name} failed: {res.stderr.strip() or res.stdout.strip()}"
        )
    try:
        rows = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"docker inspect {name} returned invalid JSON") from exc
    if not rows:
        raise RuntimeError(f"docker inspect {name} returned no container")
    return cast(dict[str, Any], rows[0])


def restricted_policy_errors(
    info: DockerContainerInfo,
    fleet: FleetConfig,
    *,
    workspace_folder: str,
    exec_user: str,
    inspected: dict[str, Any] | None = None,
    migrating: bool = False,
) -> list[str]:
    """Inspect and validate the effective Docker boundary for a restricted fleet.

    ``migrating`` skips only the checks that compare against ``fleet`` (the
    CURRENT containers.yaml config) and necessarily fail across a deliberate
    restricted->trusted migration: image, policy fingerprint, explicit
    environment, and exact network/memory/cpu/pids/tmpfs-size VALUES. Every
    FIXED security invariant about the observed container's own build still
    applies unconditionally -- profile label, home/uid/gid, no bind mounts,
    no privileged/extra capabilities, read-only rootfs, no host device/
    namespace/port exposure, no credential-shaped env, network isolation
    (``none`` or exclusively Docker-internal networks), real positive
    memory/cpu/pids bounds (with memory==swap), and each tmpfs surface's
    fixed mount flags plus a real positive ``size=`` budget (its exact
    value excepted).
    """
    errors: list[str] = []
    try:
        fleet.validate_restricted()
    except RuntimeError as exc:
        errors.append(str(exc))
    doc = inspected or inspect_container(info.name)
    host = doc.get("HostConfig") or {}
    container = doc.get("Config") or {}
    labels = container.get("Labels") or {}
    home = labels.get(SECURITY_HOME_LABEL)
    uid_text = labels.get(SECURITY_UID_LABEL)
    gid_text = labels.get(SECURITY_GID_LABEL)

    if labels.get(SECURITY_PROFILE_LABEL) != "restricted":
        errors.append("security profile label is not restricted")
    # FIXED invariant regardless of profile/config: the running image must
    # still be the one actually provisioned (no silent image swap) --
    # unlike the CURRENT-config image comparisons below, this binds the
    # container to its OWN recorded provisioning, never today's fleet.
    if labels.get(SECURITY_IMAGE_ID_LABEL) != doc.get("Image"):
        errors.append("container image ID differs from provisioned image ID")
    if not migrating:
        expected_policy = fleet.security_policy_fingerprint(workspace_folder, exec_user)
        if labels.get(SECURITY_POLICY_LABEL) != expected_policy:
            errors.append("security policy fingerprint is stale")
        if container.get("Image") != fleet.image:
            errors.append("container image differs from configured image")
        current_image = _docker(
            ["image", "inspect", "--format", "{{.Id}}", fleet.image or ""],
            timeout=30,
        )
        current_image_id = (
            current_image.stdout.strip() if current_image.returncode == 0 else ""
        )
        if not current_image_id or current_image_id != doc.get("Image"):
            errors.append("configured image reference differs from running image ID")
    if not home or not str(home).startswith("/"):
        errors.append("restricted home label is missing or invalid")
    try:
        uid = int(uid_text or "")
        gid = int(gid_text or "")
        if uid <= 0 or gid <= 0:
            raise ValueError
    except (TypeError, ValueError):
        uid = gid = -1
        errors.append("restricted exec user must have non-root uid and gid")
    env = container.get("Env") or []
    env_map = {
        item.split("=", 1)[0]: item.split("=", 1)[1]
        for item in env
        if "=" in item
    }
    if home and f"HOME={home}" not in env:
        errors.append("HOME does not target the restricted writable home")
    if not migrating:
        for name, expected in fleet.environment.items():
            if env_map.get(name) != expected:
                errors.append(
                    f"explicit environment '{name}' differs from configuration"
                )
    sensitive = sorted(
        name for name in env_map if is_sensitive_environment_name(name)
    )
    if sensitive:
        errors.append(
            "credential-shaped environment values are present: "
            + ", ".join(sensitive)
        )

    if host.get("ReadonlyRootfs") is not True:
        errors.append("root filesystem is not read-only")
    if host.get("Privileged"):
        errors.append("container is privileged")
    cap_drop = {str(v).upper() for v in (host.get("CapDrop") or [])}
    if "ALL" not in cap_drop:
        errors.append("all Linux capabilities are not dropped")
    if host.get("CapAdd"):
        errors.append("Linux capabilities are re-added")
    security_opt = [str(v).lower() for v in (host.get("SecurityOpt") or [])]
    if not any(v.startswith("no-new-privileges") for v in security_opt):
        errors.append("no-new-privileges is not enforced")
    if any("unconfined" in v for v in security_opt):
        errors.append("an unconfined security profile is present")
    if host.get("Binds"):
        errors.append("host bind mounts are present")
    if doc.get("Mounts"):
        errors.append("persistent or image-declared mounts are present")
    if host.get("Devices") or host.get("DeviceRequests"):
        errors.append("host device access is present")
    for key in ("PidMode", "IpcMode", "UTSMode", "UsernsMode"):
        value = str(host.get(key) or "")
        if value == "host" or value.startswith("container:"):
            errors.append(f"{key} shares another namespace")
    if host.get("PortBindings") or host.get("PublishAllPorts"):
        errors.append("published ports are present")
    if host.get("ExtraHosts"):
        errors.append("extra host mappings are present")

    attached_networks = set(
        ((doc.get("NetworkSettings") or {}).get("Networks") or {}).keys()
    )
    if migrating:
        # FIXED invariant independent of the current fleet's configured
        # network name: the container must be network-isolated -- either
        # no network at all (with nothing attached), or every attached
        # network verified Docker-internal. An uninspectable non-"none"
        # mode (e.g. a namespace-sharing "container:<id>" with no own
        # Networks entries) is rejected rather than treated as safe.
        network_mode = host.get("NetworkMode")
        if network_mode == "none":
            # Docker's real shape for --network none: NetworkSettings
            # reports exactly one entry keyed "none" -> {} -- not an
            # absence of entries.
            if attached_networks != {"none"}:
                errors.append(
                    "network mode is 'none' but attached networks are unexpected"
                )
        elif not attached_networks:
            errors.append(
                f"network mode {network_mode!r} has no inspectable attached networks"
            )
        else:
            for net_name in attached_networks:
                inspected_net = _docker(["network", "inspect", net_name], timeout=30)
                try:
                    net_docs = (
                        json.loads(inspected_net.stdout)
                        if inspected_net.returncode == 0
                        else []
                    )
                except json.JSONDecodeError:
                    net_docs = []
                if not net_docs or not net_docs[0].get("Internal"):
                    errors.append(
                        f"attached network {net_name!r} is not Docker-internal"
                    )
    else:
        expected_network = fleet.effective_network()
        if host.get("NetworkMode") != expected_network:
            errors.append("network mode differs from configured restricted network")
        expected_networks = {expected_network} if expected_network else set()
        if attached_networks != expected_networks:
            errors.append("attached networks differ from configured restricted network")
        if expected_network and expected_network != "none":
            network = _docker(["network", "inspect", expected_network], timeout=30)
            try:
                network_docs = json.loads(network.stdout) if network.returncode == 0 else []
            except json.JSONDecodeError:
                network_docs = []
            if not network_docs or not network_docs[0].get("Internal"):
                errors.append("configured restricted network is not Docker-internal")
            else:
                attached = (
                    ((doc.get("NetworkSettings") or {}).get("Networks") or {}).get(
                        expected_network
                    )
                    or {}
                )
                if attached.get("NetworkID") != network_docs[0].get("Id"):
                    errors.append("attached network ID differs from configured network")

    if migrating:
        # FIXED invariants independent of the current fleet's configured
        # values: real, positive bounds on memory/cpu/pids, and no extra
        # swap beyond the memory limit -- only the exact configured
        # values are exempt.
        observed_memory = int(host.get("Memory") or 0)
        if observed_memory <= 0:
            errors.append("memory limit is not a positive bound")
        elif int(host.get("MemorySwap") or 0) != observed_memory:
            errors.append("swap limit does not match the restricted no-extra-swap policy")
        if int(host.get("NanoCpus") or 0) <= 0:
            errors.append("CPU limit is not a positive bound")
        if int(host.get("PidsLimit") or 0) <= 0:
            errors.append("PID limit is not a positive bound")
    else:
        try:
            memory_bytes = _parse_size(fleet.effective_memory() or "")
            if int(host.get("Memory") or 0) != memory_bytes:
                errors.append("memory limit differs from configured limit")
            if int(host.get("MemorySwap") or 0) != memory_bytes:
                errors.append("swap limit differs from configured memory limit")
        except (TypeError, ValueError):
            errors.append("memory limit is invalid")
        effective_cpus = fleet.effective_cpus()
        if effective_cpus is None or int(host.get("NanoCpus") or 0) != int(effective_cpus * 1_000_000_000):
            errors.append("CPU limit differs from configured limit")
        if int(host.get("PidsLimit") or 0) != fleet.effective_pids_limit():
            errors.append("PID limit differs from configured limit")

    tmpfs = host.get("Tmpfs") or {}
    if migrating:
        # ``workspace_folder`` is part of the OLD restricted policy
        # fingerprint -- it may have changed together with
        # security_profile, so requiring an exact match against the
        # CURRENT config's value would wrongly defer a migration whose
        # container is otherwise fully compliant. Derive the single
        # workspace-like surface from what's actually mounted instead.
        # "/" is never a valid workspace -- restricted creation forbids
        # mounting writable tmpfs over root (defeats read-only-rootfs) --
        # so explicitly reject it even if a legitimate workspace mount is
        # ALSO present (not just when it's the sole candidate).
        if "/" in tmpfs:
            errors.append("writable tmpfs surfaces differ from restricted policy")
        non_workspace = {home, "/tmp", "/run", "/"}  # noqa: S108
        observed_workspace_candidates = set(tmpfs) - non_workspace
        if len(observed_workspace_candidates) != 1:
            errors.append("writable tmpfs surfaces differ from restricted policy")
            observed_workspace = None
        else:
            observed_workspace = next(iter(observed_workspace_candidates))
    else:
        required_tmpfs = {workspace_folder, home, "/tmp", "/run"}  # noqa: S108
        if set(tmpfs) != required_tmpfs:
            errors.append("writable tmpfs surfaces differ from restricted policy")
        observed_workspace = workspace_folder
    # FIXED flags every writable tmpfs surface must carry regardless of
    # profile/config: no setuid, no device nodes, owned by the restricted
    # exec user, private mode. Only the exact ``size=`` budget is
    # current-config-dependent (skipped during migration).
    base_flags = {"rw", "nosuid", "nodev", "exec", f"uid={uid}", f"gid={gid}", "mode=0700"}
    tmp_flags = {"rw", "nosuid", "nodev"}
    fixed_flags = {home: base_flags, "/tmp": tmp_flags, "/run": tmp_flags}  # noqa: S108
    if observed_workspace is not None:
        fixed_flags[observed_workspace] = base_flags
    expected_options = {
        workspace_folder: base_flags | {f"size={fleet.effective_workspace_size()}"},
        home: base_flags | {f"size={fleet.effective_home_size()}"},
        "/tmp": tmp_flags | {"size=512m"},  # noqa: S108
        "/run": tmp_flags | {"size=64m"},
    }
    for path, expected_opts in (fixed_flags if migrating else expected_options).items():
        actual = set(str(tmpfs.get(path, "")).split(",")) if path else set()
        if migrating:
            size_tokens = [opt for opt in actual if opt.startswith("size=")]
            size_value = -1
            if len(size_tokens) == 1:
                try:
                    size_value = _parse_size(size_tokens[0].split("=", 1)[1])
                except (TypeError, ValueError):
                    size_value = -1
            if size_value <= 0:
                errors.append(f"{path} tmpfs size budget is missing or invalid")
            actual = {opt for opt in actual if not opt.startswith("size=")}
        if actual != expected_opts:
            errors.append(f"{path} tmpfs options differ from restricted policy")
    return errors


def start_container(name: str, timeout: float = 60.0) -> None:
    """Start a stopped container (idempotent if already running)."""
    if _drivers().dispatch(name, "start")[0]:
        return
    res = _docker(["start", name], timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"docker start {name} failed: {res.stderr.strip()}")


def unpause_container(name: str, timeout: float = 60.0) -> None:
    """Unpause a paused container so liveness and evidence can be inspected."""
    _drivers().require_docker_member(name, "unpause")
    res = _docker(["unpause", name], timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"docker unpause {name} failed: {res.stderr.strip()}")


def stop_container(name: str, timeout: float = 60.0) -> None:
    """Stop a running container (idempotent if already stopped)."""
    if _drivers().dispatch(name, "stop")[0]:
        return
    res = _docker(["stop", name], timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"docker stop {name} failed: {res.stderr.strip()}")


def remove_container(
    name: str,
    force: bool = False,
    *,
    timeout: float = 120.0,
) -> None:
    """Remove a container."""
    if _drivers().dispatch(name, "remove", force=force)[0]:
        return
    args = ["rm", name]
    if force:
        args.insert(1, "-f")
    try:
        res = _docker(args, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"docker rm {name} did not finish within {timeout:.0f}s"
        ) from exc
    if res.returncode != 0:
        raise RuntimeError(f"docker rm {name} failed: {res.stderr.strip()}")


def cmd_stop(config: ContainersConfig, name: str) -> int:
    """CLI handler for ``agent-containers stop <name>`` (picker-venue-pivots
    Phase 2) -- the per-container analogue of "down"'s whole-fleet scope,
    backing the Containers pivot's gated Stop action. Refuses a leased
    container (the same "settle the claim first" discipline "down"/"rm"
    already apply at the fleet level) rather than yanking it out from under
    an active borrow.

    Routes through the same rescue-before-stop path ``down <fleet>`` already
    applies per-member for a restricted member (by current fleet config OR
    its own discovered security profile, mirroring ``down_fleet``'s exact
    admission check) -- a single-container ``stop`` must never be a cheaper
    way to skip the evidence-rescue safety net the fleet-wide command
    enforces."""
    import sys

    from .lease import get_lease

    lease = get_lease(name)
    if lease:
        print(
            f"Container '{name}' is leased to {lease.effort}; release it "
            f"first (agent-containers release {name}) before stopping.",
            file=sys.stderr,
        )
        return 1

    info = _resolve_member_info(config, name)
    if info is not None:
        from .lifecycle_ownership import lifecycle_blocker

        reason = lifecycle_blocker(config, info.name, info.labels, getattr(info, "container_id", None))
        if reason:
            print(f"Deferred: {name} ({reason})", file=sys.stderr)
            return _BUSY_EXIT
        fleet = _resolve_member_fleet(config, info)
        restricted = bool(fleet and fleet.restricted) or info.security_profile == RESTRICTED_PROFILE
        if restricted and (fleet is None or not fleet.restricted):
            # Mirrors down_fleet's exact admission check: a restricted-
            # looking container with no matching restricted fleet config
            # is deferred, never silently stopped unrescued.
            print(
                f"Deferred: {name} (restricted container has no matching "
                "restricted fleet configuration)",
                file=sys.stderr,
            )
            return _BUSY_EXIT
        if restricted and info.state == RUNNING:
            from .replacement import stop_restricted_member
            from .rescue_protocol import RescueError

            assert fleet is not None
            try:
                decision = stop_restricted_member(config, fleet, info, force_abandon=False)
            except (RescueError, RuntimeError) as exc:
                print(str(exc), file=sys.stderr)
                return _BUSY_EXIT
            if decision.status != "stopped":
                print(
                    f"Deferred: {name} ({decision.reason or 'stop deferred'})",
                    file=sys.stderr,
                )
                return _BUSY_EXIT
            print(f"Stopped: {name}")
            return 0
        if restricted and info.state in {"exited", "created"}:
            # Already stopped -- mirror down_fleet's exact accounting: a
            # verified capture must exist, or the loss is recorded, so
            # rescue status is never left missing or stale for a container
            # this command reports "stopped" without actually stopping.
            from .rescue import container_generation, record_telemetry_loss, verified_capture_for_instance
            from .rescue_protocol import RescueError

            try:
                generation = container_generation(inspect_container(info.container_id))
                if verified_capture_for_instance(name, info.container_id, generation) is None:
                    record_telemetry_loss(
                        container=name,
                        container_instance=info.container_id,
                        container_generation=generation,
                        reason="already_stopped",
                    )
            except (RescueError, RuntimeError) as exc:
                print(str(exc), file=sys.stderr)
                return _BUSY_EXIT
            print(
                f"Stopped: {name} (already stopped; tmpfs evidence "
                "unavailable or previously rescued)"
            )
            return 0
        if restricted:
            # Mirrors down_fleet's final catch-all: paused/restarting/dead/
            # other nonterminal states never reach the bare fallback below
            # unrescued -- stop_restricted_member is the only safe path for
            # a live-but-not-plain-running restricted member, and it isn't
            # safe to invoke blind here (its own liveness probe assumes a
            # running container), so defer instead of guessing.
            print(
                f"Deferred: {name} (container state {info.state!r} is not "
                "safely stoppable)",
                file=sys.stderr,
            )
            return _BUSY_EXIT

    try:
        stop_container(name)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Stopped: {name}")
    return 0


def cmd_remove(config: ContainersConfig, name: str, *, force: bool = False) -> int:
    """CLI handler for ``agent-containers remove <name>`` -- the
    per-container analogue of "rm"'s whole-fleet scope, backing the
    Containers pivot's gated Remove action. Refuses a leased container for
    the same reason `cmd_stop` does.

    Same rescue-parity rationale as ``cmd_stop`` above -- a restricted
    member (by current fleet config OR its own discovered security profile)
    is rescued before removal exactly as ``rm <fleet>`` already does
    per-member, so a single-container ``remove`` can't silently destroy
    session evidence a fleet-wide ``rm`` would have protected."""
    import sys

    from .lease import get_lease

    lease = get_lease(name)
    if lease:
        print(
            f"Container '{name}' is leased to {lease.effort}; release it "
            f"first (agent-containers release {name}) before removing.",
            file=sys.stderr,
        )
        return 1

    info = _resolve_member_info(config, name)
    if info is not None:
        from .lifecycle_ownership import lifecycle_blocker

        reason = lifecycle_blocker(config, info.name, info.labels, getattr(info, "container_id", None))
        if reason:
            print(f"Deferred: {name} ({reason})", file=sys.stderr)
            return _BUSY_EXIT
        fleet = _resolve_member_fleet(config, info)
        # Mirrors remove_fleet's exact admission logic -- see its own
        # docstring/comments for the full case table:
        #   - fleet exists and is restricted            -> rescue, no migration
        #   - fleet exists, drifted, member built restricted -> rescue, migrating=True
        #   - fleet exists, drifted, member built otherwise  -> defer (no migration path)
        #   - fleet missing entirely, member looks restricted -> defer
        #   - none of the above                          -> bare remove
        profile_drifted = fleet is not None and info.security_profile != fleet.security_profile
        restricted = bool(fleet and fleet.restricted) or info.security_profile == RESTRICTED_PROFILE or profile_drifted
        if restricted:
            if fleet is None or not fleet.restricted:
                if profile_drifted and info.security_profile != RESTRICTED_PROFILE:
                    print(
                        f"Deferred: {name} (discovered security profile "
                        f"{info.security_profile!r} has no supported migration "
                        "path; recreate it manually)",
                        file=sys.stderr,
                    )
                    return _BUSY_EXIT
                if not profile_drifted:
                    print(
                        f"Deferred: {name} (restricted container has no "
                        "matching restricted fleet configuration)",
                        file=sys.stderr,
                    )
                    return _BUSY_EXIT
                # profile_drifted and info.security_profile == RESTRICTED_PROFILE:
                # still restricted-BUILT -- full rescue/liveness, migrating=True.
                migrating = True
            else:
                migrating = False

            from .replacement import destroy_restricted_member
            from .rescue_protocol import RescueError

            assert fleet is not None
            try:
                decision = destroy_restricted_member(
                    config,
                    fleet,
                    info,
                    operation="remove",
                    force_remove=force,
                    force_abandon=False,
                    migrating=migrating,
                )
            except (RescueError, RuntimeError) as exc:
                print(str(exc), file=sys.stderr)
                return _BUSY_EXIT
            if decision.status != "removed":
                print(
                    f"Deferred: {name} ({decision.reason or 'remove deferred'})",
                    file=sys.stderr,
                )
                return _BUSY_EXIT
            print(f"Removed: {name}")
            return 0

    try:
        remove_container(name, force=force)
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Removed: {name}")
    return 0


#: Matches `__main__._BUSY_EXIT` -- the shared "operation deferred/blocked,
#: retryable" exit code convention this CLI uses across its commands.
_BUSY_EXIT = 75


def dispatch_stop_or_remove(args: argparse.Namespace) -> int:
    """``__main__``'s ``stop``/``remove`` dispatch, kept here (not inlined
    in ``__main__.py``) to stay under its own module-size budget -- see
    the module-level comment atop ``test_cli_operations.py``'s stop/remove
    section for the same convention."""
    from .config import load_config

    config = load_config()
    if args.command == "stop":
        return cmd_stop(config, args.name)
    return cmd_remove(config, args.name, force=args.force)


def cmd_release(target: str) -> int:
    """CLI handler for ``agent-containers release <target>``."""
    import sys

    from .lease import ProviderAdmissionError, release
    from .provider_ssh import remove_stale_worktree_sources

    try:
        released = release(target)
    except ProviderAdmissionError as exc:
        print(f"Release blocked: {exc}", file=sys.stderr)
        return _BUSY_EXIT
    try:
        removed = remove_stale_worktree_sources(target)
    except (OSError, RuntimeError) as exc:
        if released:
            print(f"Released: {target}")
        print(f"Picker source cleanup failed after release: {exc}", file=sys.stderr)
        return 1
    if released:
        print(f"Released: {target}")
        if removed:
            print(f"Removed Picker source registrations: {removed}")
        return 0
    if removed:
        print(f"Removed stale Picker source registrations: {removed}")
        return 0
    print(f"No lease found for '{target}'", file=sys.stderr)
    return 1
