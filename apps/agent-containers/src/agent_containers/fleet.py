"""Fleet provisioning -- create/start/stop/remove a pool of dev containers.

A *fleet* is a named pool of long-lived dev containers built from one
devcontainer spec. Containers are kept warm (stopped, not destroyed) between
uses; an effort borrows one via the lease broker.

Two provisioning backends:

* ``devcontainer_path`` set -> use the ``devcontainer`` CLI (full lifecycle:
  build, onCreate clone + rush install, postStart). Each instance is tagged
  with id-labels (including ``agent-containers.fleet``) and renamed to
  ``<prefix>-<n>``. This is Model A (repo cloned inside the container).
* ``image`` set -> ``docker run`` a warm container directly (lightweight; for
  images that already carry their tooling).

Both are the built-in Docker runtime. A fleet with ``driver`` set instead
provisions and manages members through that external runtime driver
(``runtime_drivers.py``); sizing, naming and leases stay here.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

from . import runtime_drivers
from .config import (
    SECURITY_GID_LABEL,
    SECURITY_HOME_LABEL,
    SECURITY_IMAGE_ID_LABEL,
    SECURITY_POLICY_LABEL,
    SECURITY_UID_LABEL,
    ContainersConfig,
    FleetConfig,
)
from .lifecycle import (
    DockerContainerInfo,
    _check_docker,
    _docker,
    get_container,
    inspect_container,
    list_containers,
    remove_container,
    start_container,
    stop_container,
)
from .devcontainer_launch import _devcontainer_up  # noqa: F401 -- DockerDriver.provision looks it up here
from .lifecycle_ownership import lifecycle_blocker, require_internal_fleet
from .fleet_results import FleetOperationResult, RecreateMemberError

log = logging.getLogger("agent-containers")


def _fleet_members(config: ContainersConfig, fleet_name: str) -> list[DockerContainerInfo]:
    """All existing members or deterministic-name conflicts for a fleet.

    An explicit foreign fleet label remains visible when the name occupies this
    fleet's deterministic slot, so callers can report/defer the conflict rather
    than silently ignoring or acting through the foreign configuration.
    """
    fleet = config.fleets.get(fleet_name)
    if fleet is not None and fleet.driver:
        # Strict: an unavailable driver fails the fleet operation instead of
        # making the fleet look empty.
        return runtime_drivers.driver_for_fleet(
            config, fleet_name, fleet,
        ).list_members()
    members = list_containers(config)
    prefix = None
    if fleet:
        prefix = fleet.prefix(fleet_name)
    out = []
    for c in members:
        if c.fleet == fleet_name:
            out.append(c)
        elif prefix and c.name.startswith(f"{prefix}-"):
            out.append(c)
    return out


def _next_indices(existing: list[DockerContainerInfo], prefix: str, count: int) -> list[int]:
    """Return ``count`` instance indices not already used by ``existing``."""
    used = set()
    for c in existing:
        suffix = c.name[len(prefix) + 1 :] if c.name.startswith(f"{prefix}-") else ""
        if suffix.isdigit():
            used.add(int(suffix))
    indices: list[int] = []
    n = 1
    while len(indices) < count:
        if n not in used:
            indices.append(n)
        n += 1
    return indices


def _member_host_path(parent: str, name: str, *, label: str) -> str:
    """Resolve `<parent>/<name>` and REJECT it if `name` escapes `parent`.

    `name` is a fleet member's Docker container name (`<name_prefix>-<n>`) --
    `name_prefix` is an operator-configurable string, not a validated path
    component. A prefix containing `../` could otherwise make the resolved
    member path escape the configured parent entirely, before this function's
    caller ever creates or chowns anything there.
    """
    parent_resolved = Path(parent).resolve()
    member = (parent_resolved / name).resolve()
    if parent_resolved not in member.parents:
        raise RuntimeError(
            f"Fleet member name {name!r} escapes the configured {label} "
            f"parent directory {parent!r}"
        )
    return str(member)


def _ensure_owned_dir(path: str, uid: int, gid: int) -> None:
    """Create a host bind-mount SOURCE dir (if missing) owned by uid/gid.

    Docker creates a missing bind-mount source itself, owned by whatever the
    daemon runs as (root) -- a non-root container `exec_user` could never
    write to a freshly created mount otherwise. `chown` is POSIX-only (a
    Windows Docker Desktop host shares files differently -- ownership there
    doesn't map onto a Linux container's uid/gid the same way), so this is a
    no-op on Windows; only mkdir runs there.
    """
    Path(path).mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        os.chown(path, uid, gid)


def _image_user(
    image: str,
    user: str,
    *,
    memory: str,
    cpus: float,
    pids_limit: int,
) -> tuple[int, int, str]:
    """Resolve a configured user's uid/gid/home from an image without host reach."""
    probe = (
        'uid=$(id -u "$1") && gid=$(id -g "$1") && '
        'home=$(getent passwd "$1" | cut -d: -f6) && '
        'test -n "$home" && printf "%s\\t%s\\t%s\\n" "$uid" "$gid" "$home"'
    )
    res = _docker(
        [
            "run", "--rm", "--network", "none",
            "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--memory", memory,
            "--memory-swap", memory,
            "--cpus", str(cpus),
            "--pids-limit", str(pids_limit),
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",  # noqa: S108
            "--entrypoint", "bash",
            image, "-c", probe, "--", user,
        ],
        timeout=120,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Restricted image '{image}' does not provide exec_user '{user}' "
            f"with a resolvable home: {res.stderr.strip() or res.stdout.strip()}"
        )
    parts = res.stdout.strip().split("\t")
    if len(parts) != 3:
        raise RuntimeError(
            f"Restricted image user probe returned an invalid result for '{user}'"
        )
    uid, gid, home = int(parts[0]), int(parts[1]), parts[2]
    if uid <= 0 or gid <= 0:
        raise RuntimeError(
            f"Restricted exec_user '{user}' must have a non-root uid and gid"
        )
    if not home.startswith("/") or home in {"/", "/tmp", "/run"}:  # noqa: S108
        raise RuntimeError(
            f"Restricted exec_user '{user}' has unsafe home directory '{home}'"
        )
    return uid, gid, home


def _trusted_mount_owner(image: str, user: str) -> tuple[int, int]:
    """Resolve a user's uid/gid from an image for trusted-fleet mount ownership.

    A lighter twin of `_image_user`: that probe is restricted-specific (it
    requires real memory/cpus/pids_limit values -- `None` under a trusted
    fleet's normal unset defaults -- and rejects a root exec_user, which
    trusted fleets have always allowed). This one only resolves uid/gid (no
    home-directory safety checks -- trusted fleets don't get that
    restricted-only guarantee) and explicitly permits uid/gid 0.
    """
    probe = 'id -u "$1" && id -g "$1"'
    res = _docker(
        [
            "run", "--rm", "--network", "none",
            "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",  # noqa: S108
            "--entrypoint", "bash",
            image, "-c", probe, "--", user,
        ],
        timeout=120,
    )
    if res.returncode != 0:
        raise RuntimeError(
            f"Trusted image '{image}' does not provide exec_user '{user}': "
            f"{res.stderr.strip() or res.stdout.strip()}"
        )
    lines = res.stdout.strip().splitlines()
    if len(lines) != 2:
        raise RuntimeError(
            f"Trusted image user probe returned an invalid result for '{user}'"
        )
    return int(lines[0]), int(lines[1])


def _image_id(image: str) -> str:
    """Resolve the immutable local Docker image ID for a configured reference."""
    res = _docker(["image", "inspect", "--format", "{{.Id}}", image], timeout=30)
    image_id = res.stdout.strip() if res.returncode == 0 else ""
    if not image_id:
        raise RuntimeError(
            f"Could not resolve immutable image ID for '{image}': "
            f"{res.stderr.strip() or res.stdout.strip()}"
        )
    return image_id


def _validate_restricted_network(network: str) -> None:
    """Require no network or a user-defined Docker-internal network."""
    lowered = network.lower()
    if lowered == "none":
        return
    if lowered in {"host", "bridge", "default"} or lowered.startswith("container:"):
        raise RuntimeError(
            f"Restricted network '{network}' is not isolated; use 'none' or "
            "a user-defined Docker internal network"
        )
    inspected = _docker(["network", "inspect", network], timeout=30)
    if inspected.returncode != 0:
        raise RuntimeError(
            f"Restricted network '{network}' is unavailable: "
            f"{inspected.stderr.strip() or inspected.stdout.strip()}"
        )
    try:
        networks = json.loads(inspected.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Restricted network '{network}' returned invalid inspect data"
        ) from exc
    if not networks or not networks[0].get("Internal"):
        raise RuntimeError(
            f"Restricted network '{network}' must be created with --internal"
        )


def _image_run(
    fleet_name: str,
    fleet: FleetConfig,
    name: str,
    *,
    workspace_folder: str,
    exec_user: str,
) -> str:
    """Run one warm container directly from an image; return its name."""
    require_internal_fleet(fleet)
    image = fleet.image
    if image is None:
        raise RuntimeError(f"Fleet '{fleet_name}' needs 'image'")
    from . import dispatch_projection
    args = dispatch_projection.creation_args(fleet_name, fleet, name)
    if fleet.restricted:
        network, memory = fleet.effective_network(), fleet.effective_memory()
        cpus, pids_limit = fleet.effective_cpus(), fleet.effective_pids_limit()
        if network is None or memory is None or cpus is None or pids_limit is None:
            raise RuntimeError(f"Restricted fleet '{fleet_name}' has unset resource limits")
        _validate_restricted_network(network)
        uid, gid, home = _image_user(image, exec_user, memory=memory, cpus=cpus,
                                     pids_limit=pids_limit)
        image_id = _image_id(image)
        if home == workspace_folder or workspace_folder in {
            "/", "/tmp", "/run",  # noqa: S108
        }:
            raise RuntimeError(
                f"Restricted workspace_folder '{workspace_folder}' is unsafe"
            )
        policy = fleet.security_policy_fingerprint(workspace_folder, exec_user)
        args += [
            "--label", f"{SECURITY_POLICY_LABEL}={policy}",
            "--label", f"{SECURITY_HOME_LABEL}={home}",
            "--label", f"{SECURITY_UID_LABEL}={uid}",
            "--label", f"{SECURITY_GID_LABEL}={gid}",
            "--label", f"{SECURITY_IMAGE_ID_LABEL}={image_id}",
        ]
        # All writable surfaces are size-bounded tmpfs. No host path or
        # persistent cross-tenant volume is mounted.
        args += [
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--network", network,
            "--memory", memory,
            "--memory-swap", memory,
            "--cpus", str(cpus),
            "--pids-limit", str(pids_limit),
            "--env", f"HOME={home}",
            "--tmpfs",
            (
                f"{workspace_folder}:rw,nosuid,nodev,"
                f"exec,size={fleet.effective_workspace_size()},"
                f"uid={uid},gid={gid},mode=0700"
            ),
            "--tmpfs",
            (
                f"{home}:rw,nosuid,nodev,"
                f"exec,size={fleet.effective_home_size()},"
                f"uid={uid},gid={gid},mode=0700"
            ),
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m",  # noqa: S108
            "--tmpfs", "/run:rw,nosuid,nodev,size=64m",
        ]
    else:
        # Historical trusted-development behavior: make the host gateway
        # reachable for credential relays and local development services.
        args += ["--add-host=host.docker.internal:host-gateway"]
        network, memory = fleet.effective_network(), fleet.effective_memory()
        if network:
            args += ["--network", network]
        if memory:
            args += ["--memory", memory]
        if fleet.effective_cpus() is not None:
            args += ["--cpus", str(fleet.effective_cpus())]
        if fleet.effective_pids_limit() is not None:
            args += ["--pids-limit", str(fleet.effective_pids_limit())]
        # Optional real, host-backed persistence for full-harness-projection
        # (see visions/plugins/agent-containers's full-harness-projection-trusted):
        # an image-backed trusted fleet otherwise has no persistence mechanism
        # at all (code_model's "mount" variant remains unimplemented).
        # Each fleet member gets its OWN subdirectory (keyed by its unique
        # container `name`) under the configured parent path -- mounting the
        # bare configured path directly would let every member of a
        # size > 1 fleet collide on the same host directory.
        if fleet.host_workspace_path or (fleet.host_home_path and fleet.home_folder):
            # Docker creates a missing bind-mount SOURCE directory itself,
            # owned by whatever the daemon runs as (root) -- the configured,
            # normally non-root exec_user could never write to a freshly
            # created mount. Pre-create + chown each member directory to the
            # exec_user's real uid/gid, resolved via a TRUSTED-specific probe
            # (not the restricted-only `_image_user`, which requires real
            # memory/cpus/pids_limit values -- `None` under trusted's normal
            # unset defaults -- and rejects a root exec_user, which trusted
            # fleets have always allowed).
            uid, gid = _trusted_mount_owner(image, exec_user)
            if fleet.host_workspace_path:
                member_workspace = _member_host_path(
                    fleet.host_workspace_path, name, label="host_workspace_path"
                )
                _ensure_owned_dir(member_workspace, uid, gid)
                args += ["-v", f"{member_workspace}:{workspace_folder}"]
            if fleet.host_home_path and fleet.home_folder:
                member_home = _member_host_path(
                    fleet.host_home_path, name, label="host_home_path"
                )
                _ensure_owned_dir(member_home, uid, gid)
                args += ["-v", f"{member_home}:{fleet.home_folder}"]
        if fleet.systemd_capable:
            # A working `systemd --user` (for the venue's own maintenance
            # timers) needs CAP_SYS_ADMIN + a writable /sys/fs/cgroup +
            # writable/executable /run + a container marker + (for visible
            # PID1 boot logging) an allocated tty. Docker's default
            # /sys/fs/cgroup mount is read-only even under `trusted`; a raw
            # host bind-mount of it does NOT work (cgroup-namespace path
            # mismatch) -- an in-container remount at startup is the fix.
            # Validated live against a real, unprivileged container -- see
            # the effort/issue this landed from.
            #
            # `--user root`: PID 1 (systemd itself) must boot as root
            # regardless of the image's own default `USER` -- `exec_user`
            # only governs LATER `docker exec` calls for actual work, never
            # the container's own entrypoint process. Without this, an image
            # with a non-root default USER would run `mount`/systemd as that
            # user and fail to boot (mount(2) needs CAP_SYS_ADMIN in the
            # calling process's effective set, which a non-root PID 1 is not
            # guaranteed to have even though the capability is granted to the
            # container). Systemd itself drops to per-service users for real
            # workloads via its own unit files -- exactly like a normal
            # machine's init.
            args += [
                "--user", "root",
                "--cap-add", "SYS_ADMIN",
                "--tmpfs", "/run:rw,exec",
                "--tmpfs", "/run/lock:rw,exec",
                "-t",
                "--env", "container=docker",
            ]
    for key, value in sorted(fleet.environment.items()):
        args += ["--env", f"{key}={value}"]
    if fleet.systemd_capable:
        # The image must provide `systemd`/`systemd-sysv`/`dbus-user-session`
        # itself -- this plugin only wires the launch, it does not install
        # systemd into the image.
        cmd = [
            "bash", "-c",
            "mount -o remount,rw /sys/fs/cgroup && exec /lib/systemd/systemd",
        ]
    else:
        cmd = ["sleep", "infinity"]
    args += [image, *cmd]
    res = dispatch_projection.run_image(fleet, args, run=_docker)
    if res.returncode != 0:
        raise RuntimeError(f"docker run failed for {name}: {res.stderr.strip()}")
    return name


def reconcile_up(
    config: ContainersConfig,
    fleet_name: str,
    count: int | None = None,
    recreate: bool = False,
    force_abandon: bool = False,
) -> FleetOperationResult:
    """Provision (or top up) a fleet to ``count`` containers.

    Returns independent create/recreate/defer results. Existing members are
    left in place (warm reuse).

    ``recreate`` addresses image/policy drift: a restricted fleet's containers
    pin the image ID and security policy they were built against, so after the
    fleet image is rebuilt (or the policy changes) a still-running member no
    longer matches and dispatch is refused. Without ``recreate`` such drift
    raises (the historical behavior); with it, the drifted members are removed
    and re-provisioned on the current image/policy -- including a fleet's
    ``security_profile`` itself relaxing (restricted->trusted). Active,
    unknown, or leased members remain running and are reported as deferred.
    Container names are
    deterministic, but replacement is admitted only after any lease is
    released.
    """
    fleet = config.fleets.get(fleet_name)
    if fleet is None:
        raise RuntimeError(
            f"Fleet '{fleet_name}' is not defined in containers.yaml"
        )
    require_internal_fleet(fleet)
    driver = runtime_drivers.driver_for_fleet(config, fleet_name, fleet)
    if not fleet.driver:
        _check_docker()
    if not fleet.driver and not fleet.devcontainer_path and not fleet.image:
        raise RuntimeError(
            f"Fleet '{fleet_name}' needs either 'devcontainer_path' or 'image'"
        )
    if fleet.restricted and fleet.devcontainer_path:
        raise RuntimeError(
            f"Restricted fleet '{fleet_name}' must use the image backend; "
            "devcontainer workspace mounts cannot provide the no-host-worktree boundary"
        )
    if fleet.restricted:
        fleet.validate_restricted()
        config.acp_command_for(fleet)

    target = count if count is not None else fleet.size
    existing = _fleet_members(config, fleet_name)
    for member in existing:
        reason = lifecycle_blocker(config, member.name, member.labels, getattr(member, "container_id", None))
        if reason:
            raise RuntimeError(reason)
    workspace_folder = fleet.workspace_folder or config.workspace_folder
    exec_user = fleet.exec_user or config.exec_user
    if fleet.restricted:
        current_image_id = _image_id(fleet.image or "") if existing else None
        expected_policy = fleet.security_policy_fingerprint(
            workspace_folder,
            exec_user,
        )
        stale = [
            c
            for c in existing
            if (
                getattr(c, "fleet", None) is not None
                and getattr(c, "fleet", None) != fleet_name
            )
            or c.security_profile != fleet.security_profile
            or c.security_policy != expected_policy
            or (current_image_id and c.security_image_id != current_image_id)
        ]
        if stale:
            if not recreate:
                raise RuntimeError(
                    f"Restricted fleet '{fleet_name}' has containers with a stale "
                    f"or mismatched security policy: "
                    f"{', '.join(c.name for c in stale)}. "
                    "Recreate them before dispatch (pass recreate=True / "
                    "`up --recreate`)."
                )
            from .replacement import destroy_restricted_member
            from .rescue_protocol import RescueError

            result = FleetOperationResult()
            removed_names = set()
            for member in stale:
                if (
                    getattr(member, "fleet", None)
                    and getattr(member, "fleet", None) != fleet_name
                ):
                    result.deferred[member.name] = (
                        f"container fleet label {member.fleet!r} conflicts with "
                        f"requested fleet {fleet_name!r}"
                    )
                    continue
                log.info(
                    "Recreating drifted fleet container %s (image/policy mismatch)",
                    member.name,
                )
                try:
                    decision = destroy_restricted_member(
                        config,
                        fleet,
                        member,
                        operation="recreate",
                        force_remove=True,
                        force_abandon=force_abandon,
                    )
                except RescueError as exc:
                    result.deferred[member.name] = str(exc)
                    continue
                except RuntimeError as exc:
                    result.deferred[member.name] = str(exc)
                    continue
                if decision.status == "removed":
                    removed_names.add(member.name)
                    result.removed.append(member.name)
                    if decision.rescue:
                        result.rescues[member.name] = decision.rescue
                    if decision.telemetry_abandoned:
                        result.telemetry_abandoned.append(member.name)
                else:
                    result.deferred[member.name] = (
                        decision.reason or "replacement deferred"
                    )
            existing = [c for c in existing if c.name not in removed_names]
        else:
            result = FleetOperationResult()
    else:
        # A fleet's security_profile can relax while a member built under
        # the old profile is still live (copilot-extensions#4933).
        drifted = [c for c in existing if c.security_profile != fleet.security_profile]
        if drifted:
            if not recreate:
                raise RuntimeError(
                    f"Fleet '{fleet_name}' has containers whose discovered security "
                    f"profile no longer matches its configured profile "
                    f"({fleet.security_profile!r}): {', '.join(c.name for c in drifted)}. "
                    "Recreate them before dispatch (pass recreate=True / `up --recreate`)."
                )
            from .replacement import destroy_drifted_restricted_members
            result = destroy_drifted_restricted_members(
                config, fleet, fleet_name, drifted,
                operation="recreate", force_abandon=force_abandon,
            )
            existing = [c for c in existing if c.name not in result.removed]
        else:
            result = FleetOperationResult()
    need = target - len(existing)
    if need <= 0:
        log.info(
            "Fleet '%s' already has %d/%d containers", fleet_name, len(existing), target
        )
        return result

    prefix = fleet.prefix(fleet_name)
    indices = _next_indices(existing, prefix, need)
    for idx in indices:
        name = f"{prefix}-{idx}"
        log.info("Provisioning fleet container %s (runtime %s)", name, driver.name)
        result.created.append(
            driver.provision(
                name=name, workspace_folder=workspace_folder, exec_user=exec_user,
            )
        )
        if name in result.removed:
            result.recreated.append(name)
    return result


def up(
    config: ContainersConfig,
    fleet_name: str,
    count: int | None = None,
    recreate: bool = False,
    force_abandon: bool = False,
) -> list[str]:
    """Compatibility wrapper returning only members created during this call."""
    return reconcile_up(
        config,
        fleet_name,
        count=count,
        recreate=recreate,
        force_abandon=force_abandon,
    ).created


def recreate_member(
    config: ContainersConfig,
    name: str,
    *,
    expected_container_id: str,
    timeout: float = 600.0,
) -> dict[str, str | bool]:
    """Recreate one trusted fleet member after an identity-checked remove."""
    if runtime_drivers.has_docker_fleets(config):
        _check_docker()
    info = get_container(config, name)
    if info is None:
        raise RuntimeError(f"Container '{name}' is not a discovered fleet member")
    if info.container_id.lower() != expected_container_id.lower():
        raise RuntimeError(
            f"Container '{name}' identity changed before recreation"
        )
    fleet_name = info.fleet or ""
    fleet = config.fleets.get(fleet_name)
    if fleet is None:
        raise RuntimeError(
            f"Container '{name}' has no matching fleet configuration"
        )
    require_internal_fleet(fleet)
    reason = lifecycle_blocker(config, info.name, info.labels, getattr(info, "container_id", None))
    if reason:
        raise RuntimeError(reason)
    if fleet.restricted or info.security_profile != "trusted":
        raise RuntimeError(
            "Targeted parity recreation is supported only for trusted fleets"
        )

    old_id = info.container_id
    # Remove the exact selected incarnation. A driver member's raw id may be
    # shared by another runtime, so its fleet-qualified handle is used; the
    # raw id remains the identity compared above and below.
    remove_container(
        runtime_drivers.route_handle(info) if info.driver else old_id,
        force=True, timeout=timeout,
    )
    workspace_folder = fleet.workspace_folder or config.workspace_folder
    exec_user = fleet.exec_user or config.exec_user
    try:
        runtime_drivers.driver_for_fleet(config, fleet_name, fleet).provision(
            name=name, workspace_folder=workspace_folder, exec_user=exec_user,
        )
    except Exception as exc:
        raise RecreateMemberError(
            f"Container '{name}' was removed but its replacement failed",
            old_container_removed=True,
        ) from exc

    try:
        replacement = get_container(config, name)
        if replacement is None:
            raise RuntimeError(
                f"Container '{name}' replacement was not discoverable"
            )
        if replacement.state != "running":
            raise RuntimeError(
                f"Container '{name}' replacement is not running "
                f"(state={replacement.state!r})"
            )
        if (
            replacement.name != name
            or replacement.fleet != fleet_name
            or replacement.security_profile != "trusted"
        ):
            raise RuntimeError(
                f"Container '{name}' replacement does not match its trusted fleet"
            )
        if replacement.container_id.lower() == old_id.lower():
            raise RuntimeError(
                f"Container '{name}' recreation preserved the old identity"
            )
    except Exception as exc:
        raise RecreateMemberError(
            str(exc),
            old_container_removed=True,
        ) from exc
    return {
        "name": name,
        "old_container_id": old_id,
        "new_container_id": replacement.container_id,
        "running": True,
        "identity_changed": True,
    }


def down_fleet(
    config: ContainersConfig,
    fleet_name: str,
    *,
    force_abandon: bool = False,
) -> FleetOperationResult:
    """Stop members independently, rescuing restricted tmpfs evidence first."""
    result = FleetOperationResult()
    fleet = config.fleets.get(fleet_name)
    if fleet is not None:
        require_internal_fleet(fleet)
    for c in _fleet_members(config, fleet_name):
        reason = lifecycle_blocker(config, c.name, c.labels, getattr(c, "container_id", None))
        if reason:
            result.deferred[c.name] = reason
            continue
        if c.fleet and c.fleet != fleet_name:
            result.deferred[c.name] = (
                f"container fleet label {c.fleet!r} conflicts with "
                f"requested fleet {fleet_name!r}"
            )
            continue
        restricted = (fleet and fleet.restricted) or c.security_profile == "restricted"
        if restricted and (fleet is None or not fleet.restricted):
            result.deferred[c.name] = (
                "restricted container has no matching restricted fleet configuration"
            )
            continue
        if restricted and fleet is not None and c.state == "running":
            from .replacement import stop_restricted_member
            from .rescue_protocol import RescueError

            try:
                decision = stop_restricted_member(
                    config,
                    fleet,
                    c,
                    force_abandon=force_abandon,
                )
            except RescueError as exc:
                result.deferred[c.name] = str(exc)
                continue
            except RuntimeError as exc:
                result.deferred[c.name] = str(exc)
                continue
            if decision.status != "stopped":
                result.deferred[c.name] = decision.reason or "stop deferred"
                continue
            if decision.rescue:
                result.rescues[c.name] = decision.rescue
            if decision.telemetry_abandoned:
                result.telemetry_abandoned.append(c.name)
            result.stopped.append(c.name)
        elif restricted and c.state in {"exited", "created"}:
            from .rescue import (
                container_generation,
                record_telemetry_loss,
                verified_capture_for_instance,
            )
            from .rescue_protocol import RescueError

            try:
                generation = container_generation(inspect_container(c.container_id))
                if (
                    verified_capture_for_instance(
                        c.name,
                        c.container_id,
                        generation,
                    )
                    is None
                ):
                    record_telemetry_loss(
                        container=c.name,
                        container_instance=c.container_id,
                        container_generation=generation,
                        reason="already_stopped",
                    )
            except RescueError as exc:
                result.deferred[c.name] = str(exc)
                continue
            except RuntimeError as exc:
                result.deferred[c.name] = str(exc)
                continue
            result.unchanged[c.name] = (
                "already stopped; tmpfs evidence unavailable or previously rescued"
            )
        elif restricted:
            result.deferred[c.name] = (
                f"container state {c.state!r} is not safely stoppable"
            )
        elif c.is_running:
            stop_container(c.name)
            result.stopped.append(c.name)
    return result


def down(
    config: ContainersConfig,
    fleet_name: str,
    force_abandon: bool = False,
) -> list[str]:
    """Compatibility wrapper returning only members stopped during this call."""
    return down_fleet(
        config,
        fleet_name,
        force_abandon=force_abandon,
    ).stopped


def rescue_capture_fleet(
    config: ContainersConfig,
    fleet_name: str,
) -> FleetOperationResult:
    """Rescue-capture running restricted members' session evidence, non-destructively.

    Reuses `down_fleet`'s exact same per-member admission/idleness gating (via
    `replacement.rescue_capture_restricted_member`), but never stops or removes a
    member -- an always-on fleet keeps running untouched while its Copilot
    session-state evidence is periodically shuttled out to `$STATE_DIR/rescues/`
    for `session-sync` to publish onward.
    """
    result = FleetOperationResult()
    fleet = config.fleets.get(fleet_name)
    if fleet is None:
        raise RuntimeError(f"Fleet '{fleet_name}' is not defined in containers.yaml")
    for c in _fleet_members(config, fleet_name):
        if c.fleet and c.fleet != fleet_name:
            result.deferred[c.name] = (
                f"container fleet label {c.fleet!r} conflicts with "
                f"requested fleet {fleet_name!r}"
            )
            continue
        restricted = (fleet and fleet.restricted) or c.security_profile == "restricted"
        if not restricted or fleet is None or not fleet.restricted:
            result.deferred[c.name] = (
                "rescue-capture is restricted-fleet only" if not restricted else
                "restricted container has no matching restricted fleet configuration"
            )
            continue

        from .replacement import rescue_capture_restricted_member
        from .rescue_protocol import RescueError

        try:
            decision = rescue_capture_restricted_member(config, fleet, c)
        except RescueError as exc:
            result.deferred[c.name] = str(exc)
            continue
        except RuntimeError as exc:
            result.deferred[c.name] = str(exc)
            continue
        if decision.status != "captured":
            result.deferred[c.name] = decision.reason or "rescue-capture deferred"
            continue
        if decision.rescue:
            result.rescues[c.name] = decision.rescue
        result.captured.append(c.name)
    return result


def start(config: ContainersConfig, fleet_name: str) -> list[str]:
    """Start all stopped or running-but-unready containers in a fleet."""
    from .external_driver import is_member_ready
    from .lifecycle import restricted_policy_errors

    fleet = config.fleets.get(fleet_name)
    if fleet is None:
        raise RuntimeError(f"Fleet '{fleet_name}' is not defined in containers.yaml")
    require_internal_fleet(fleet)
    started = []
    for c in _fleet_members(config, fleet_name):
        reason = lifecycle_blocker(config, c.name, c.labels, getattr(c, "container_id", None))
        if reason:
            raise RuntimeError(reason)
        if not c.is_running or not is_member_ready(c):
            if fleet.restricted or c.security_profile == "restricted":
                if not fleet.restricted or c.security_profile != "restricted":
                    raise RuntimeError(
                        f"Container '{c.name}' security profile does not match its fleet"
                    )
                errors = restricted_policy_errors(
                    c,
                    fleet,
                    workspace_folder=fleet.workspace_folder or config.workspace_folder,
                    exec_user=fleet.exec_user or config.exec_user,
                )
                if errors:
                    raise RuntimeError(
                        f"Container '{c.name}' does not satisfy the restricted "
                        f"security policy: {'; '.join(errors)}"
                    )
            start_container(c.name)
            started.append(c.name)
    return started


def remove_fleet(
    config: ContainersConfig,
    fleet_name: str,
    *,
    force: bool = False,
    force_abandon: bool = False,
) -> FleetOperationResult:
    """Remove fleet members independently, deferring unsafe restricted members."""
    result = FleetOperationResult()
    requested_fleet = config.fleets.get(fleet_name)
    if requested_fleet is not None:
        require_internal_fleet(requested_fleet)
    for c in _fleet_members(config, fleet_name):
        reason = lifecycle_blocker(config, c.name, c.labels, getattr(c, "container_id", None))
        if reason:
            result.deferred[c.name] = reason
            continue
        if c.fleet and c.fleet != fleet_name:
            result.deferred[c.name] = (
                f"container fleet label {c.fleet!r} conflicts with "
                f"requested fleet {fleet_name!r}"
            )
            continue
        fleet = requested_fleet
        profile_drifted = fleet is not None and c.security_profile != fleet.security_profile
        if (fleet and fleet.restricted) or c.security_profile == "restricted" or profile_drifted:
            if fleet is None or not fleet.restricted:
                if profile_drifted and c.security_profile != "restricted":
                    # No migration path (e.g. unlabeled "unknown") -- defer,
                    # don't fall to the unguarded removal below (#4933).
                    result.deferred[c.name] = (
                        f"discovered security profile {c.security_profile!r} has no "
                        "supported migration path; recreate it manually"
                    )
                    continue
                if profile_drifted and fleet is not None:
                    # Still restricted-BUILT -- full rescue/liveness,
                    # migrating=True.
                    from .replacement import destroy_restricted_member
                    from .rescue_protocol import RescueError
                    try:
                        decision = destroy_restricted_member(
                            config, fleet, c, operation="remove",
                            force_remove=force, force_abandon=force_abandon,
                            migrating=True,
                        )
                    except (RescueError, RuntimeError) as exc:
                        result.deferred[c.name] = str(exc)
                        continue
                    if decision.status != "removed":
                        result.deferred[c.name] = decision.reason or "removal deferred"
                        continue
                    if decision.rescue:
                        result.rescues[c.name] = decision.rescue
                    if decision.telemetry_abandoned:
                        result.telemetry_abandoned.append(c.name)
                    result.removed.append(c.name)
                    continue
                result.deferred[c.name] = (
                    "restricted container has no matching restricted fleet configuration"
                )
                continue
            from .replacement import destroy_restricted_member
            from .rescue_protocol import RescueError

            try:
                decision = destroy_restricted_member(
                    config,
                    fleet,
                    c,
                    operation="remove",
                    force_remove=force,
                    force_abandon=force_abandon,
                )
            except RescueError as exc:
                result.deferred[c.name] = str(exc)
                continue
            except RuntimeError as exc:
                result.deferred[c.name] = str(exc)
                continue
            if decision.status != "removed":
                result.deferred[c.name] = decision.reason or "removal deferred"
                continue
            if decision.rescue:
                result.rescues[c.name] = decision.rescue
            if decision.telemetry_abandoned:
                result.telemetry_abandoned.append(c.name)
        else:
            remove_container(c.name, force=force)
        result.removed.append(c.name)
    return result


def rm(
    config: ContainersConfig,
    fleet_name: str,
    force: bool = False,
    force_abandon: bool = False,
) -> list[str]:
    """Compatibility wrapper returning only members removed during this call."""
    return remove_fleet(
        config,
        fleet_name,
        force=force,
        force_abandon=force_abandon,
    ).removed
