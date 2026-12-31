"""Tests for Podman 5.x Komodo inspect verification, multi-container stacks, and config mounts."""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from fleet_manager.komodo_evidence import native_fingerprint
from fleet_manager.komodo_workload import (
    CompanionServiceSpec,
    ConfigMountSpec,
    KomodoProjectCensus,
    KomodoWorkloadSelection,
    VolumeMountSpec,
    server_identity,
)
from fleet_manager.komodo_workload_specs import (
    CONFIG_REVISION_LABEL,
    service_config_revision,
    verify_docker_service_container,
)
from fleet_manager.planning import PlanError, canonical, digest
from fleet_manager.podman_verifier import (
    normalize_image_digest,
    verify_podman_container_limits,
    verify_podman_engine_observation,
    verify_podman_image_digest,
    verify_podman_periphery_readback,
    verify_podman_volume_identity,
    verify_rootless_podman_socket,
)
from test_komodo_workload import (
    IMAGE,
    IMAGE_ID,
    STACK,
    Backend,
    WorkloadRig,
    protocol,
)
from test_runtime_admission import harness as harness  # noqa: PLC0414
from test_runtime_identity import keys as keys  # noqa: PLC0414

RAW_IMAGE_HEX = "e" * 64
PODMAN_SOCK = "/run/user/1000/podman/podman.sock"
APPROVED_CONFIG_ROOT = "/srv/configs/example-stack"
COMP_IMAGE_A = "example.invalid/companion-a@sha256:" + "1" * 64
COMP_IMAGE_A_ID = "sha256:" + "2" * 64
COMP_IMAGE_B = "example.invalid/companion-b@sha256:" + "3" * 64
COMP_IMAGE_B_ID = "sha256:" + "4" * 64


def podman_volume(name: str, *, user: str = "svc-example") -> dict[str, Any]:
    return {
        "Name": name,
        "Driver": "local",
        "Scope": "local",
        "Options": None,
        "Anonymous": False,
        "CreatedAt": "2026-06-01T00:00:00Z",
        "Mountpoint": f"/home/{user}/.local/share/containers/storage/volumes/{name}/_data",
        "Labels": {},
    }


def config_materialization(
    source_path: str,
    *,
    approved_root: str = APPROVED_CONFIG_ROOT,
    real_path: str | None = None,
    real_approved_root: str | None = None,
    symlink_free: bool = True,
    sha256: str = "a" * 64,
) -> bytes:
    return canonical({
        "source_path": source_path,
        "real_path": source_path if real_path is None else real_path,
        "approved_root": approved_root,
        "real_approved_root": approved_root if real_approved_root is None else real_approved_root,
        "symlink_free": symlink_free,
        "sha256": sha256,
    })


def podman_engine_observation(
    *,
    engine: str = "podman",
    rootless: bool = True,
    uid: int = 1000,
    socket: str = PODMAN_SOCK,
    server_public_key: str = "existing-physical-server-key",
) -> bytes:
    return canonical({
        "engine": engine,
        "rootless": rootless,
        "uid": uid,
        "socket": socket,
        "server_public_key": server_public_key,
    })


def _new_backend() -> Any:
    return cast(Any, Backend)()


def _new_rig(tmp_path: Path, harness_obj: Any, backend: Any, endpoint: str) -> Any:
    return cast(Any, WorkloadRig)(tmp_path, harness_obj, backend, endpoint)


class _PodmanBackend(Backend):
    def __init__(self) -> None:
        cast(Any, super()).__init__()
        self.volumes: dict[str, dict[str, Any]] = {
            "home-a": podman_volume("home-a"),
            "workspace-a": podman_volume("workspace-a"),
            "cache-a": podman_volume("cache-a"),
            "sidecar-data": podman_volume("sidecar-data"),
        }
        self.image["Id"] = RAW_IMAGE_HEX
        self.companion_images: dict[str, dict[str, Any]] = {
            COMP_IMAGE_A: {
                "Id": COMP_IMAGE_A_ID.removeprefix("sha256:"),
                "RepoDigests": [COMP_IMAGE_A],
                "Config": {"Env": ["PATH=/usr/bin"], "User": "", "Cmd": ["serve"], "Entrypoint": []},
            },
            COMP_IMAGE_B: {
                "Id": COMP_IMAGE_B_ID.removeprefix("sha256:"),
                "RepoDigests": [COMP_IMAGE_B],
                "Config": {"Env": ["PATH=/usr/bin"], "User": "", "Cmd": ["watch"], "Entrypoint": []},
            },
        }
        self.containers_by_service: dict[str, dict[str, Any]] = {}

    def build_podman_containers(self, selected: KomodoWorkloadSelection) -> None:
        primary: dict[str, Any] = cast(Any, super()).runtime()
        primary["Image"] = RAW_IMAGE_HEX
        primary["HostConfig"]["NanoCpus"] = 0
        primary["HostConfig"]["CpuQuota"] = selected.cpu_millis * 100
        primary["HostConfig"]["CpuPeriod"] = 100000
        primary["Mounts"].extend([
            {
                "Type": "volume",
                "Name": vol.name,
                "Destination": vol.mount_path,
                "RW": not vol.read_only,
                "Source": self.volumes[vol.name]["Mountpoint"],
            }
            for vol in selected.extra_volumes
        ])
        primary["Mounts"].extend([
            {
                "Type": "bind",
                "Destination": cm.target_path,
                "RW": False,
                "Source": cm.source_path,
                "Mode": f"ro,{cm.selinux_mode}" if cm.selinux_mode in ("Z", "z") else "ro",
            }
            for cm in selected.config_mounts
        ])
        self.containers_by_service = {"worker": primary}
        compose_services = selected.compose()["services"]
        for idx, comp in enumerate(selected.companion_services, start=1):
            comp_mounts: list[dict[str, Any]] = [
                {
                    "Type": "volume",
                    "Name": v.name,
                    "Destination": v.mount_path,
                    "RW": not v.read_only,
                    "Source": self.volumes[v.name]["Mountpoint"],
                }
                for v in comp.volumes
            ]
            comp_mounts.extend([
                {
                    "Type": "bind",
                    "Destination": cm.target_path,
                    "RW": False,
                    "Source": cm.source_path,
                    "Mode": f"ro,{cm.selinux_mode}" if cm.selinux_mode in ("Z", "z") else "ro",
                }
                for cm in comp.config_mounts
            ])
            comp_img_cfg = cast(dict[str, Any], self.companion_images[comp.image]["Config"])
            self.containers_by_service[comp.name] = {
                "Id": str(idx) * 64,
                "Image": comp.image_id.removeprefix("sha256:"),
                "Config": {
                    "Image": comp.image,
                    "User": "",
                    "Env": ["PATH=/usr/bin", *(f"{k}={v}" for k, v in comp.environment)],
                    "Cmd": comp_img_cfg["Cmd"],
                    "Entrypoint": [],
                    "Tty": False,
                    "Labels": {
                        **compose_services[comp.name]["labels"],
                        "com.docker.compose.project": "worker-stack",
                        "com.docker.compose.service": comp.name,
                    },
                },
                "State": {
                    "Running": True,
                    "Status": "running",
                    "Paused": False,
                    "Restarting": False,
                    "Dead": False,
                    "Pid": 200 + idx,
                    "StartedAt": "2026-06-01T00:00:00Z",
                },
                "HostConfig": {
                    "Privileged": False,
                    "Memory": comp.memory_bytes,
                    "MemorySwap": comp.memory_bytes,
                    "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
                    "NanoCpus": 0,
                    "CpuQuota": comp.cpu_millis * 100,
                    "CpuPeriod": 100000,
                    "CapAdd": [],
                    "PidMode": "",
                    "PortBindings": {},
                    "Tmpfs": {},
                    "NetworkMode": "worker-stack_default",
                },
                "Mounts": comp_mounts,
            }

    def response(self, path: str, body: dict[str, Any]) -> Any:
        if path == "/read/InspectImage" and body["image"] in self.companion_images:
            self.calls.append((path, body))
            return self.companion_images[body["image"]]
        if path == "/read/ListStackServices":
            self.calls.append((path, body))
            declared: set[str] = set(self.containers_by_service)
            stack_obj = getattr(self, "stack", None)
            if isinstance(stack_obj, dict):
                cfg = stack_obj.get("config")
                if isinstance(cfg, dict) and isinstance(cfg.get("file_contents"), str):
                    compose = json.loads(cfg["file_contents"])
                    if isinstance(compose, dict) and isinstance(compose.get("services"), dict):
                        declared.update(compose["services"].keys())
            items: list[dict[str, Any]] = []
            for svc in sorted(declared):
                container = self.containers_by_service.get(svc)
                items.append({
                    "stack_id": body["stack"],
                    "service": svc,
                    "container": (
                        {"id": container["Id"], "name": f"worker-stack-{svc}-1"}
                        if container is not None
                        else None
                    ),
                })
            return items
        if path == "/read/InspectStackContainer":
            self.calls.append((path, body))
            return self.containers_by_service[body["service"]]
        if path == "/execute/DeployStack":
            res = cast(Any, super()).response(path, body)
            selected = cast(KomodoWorkloadSelection, self.selected)
            self.build_podman_containers(selected)
            return res
        return cast(Any, super()).response(path, body)


def test_normalize_and_verify_podman_image_digest() -> None:
    assert normalize_image_digest(RAW_IMAGE_HEX) == "sha256:" + RAW_IMAGE_HEX
    assert normalize_image_digest("sha256:" + RAW_IMAGE_HEX) == "sha256:" + RAW_IMAGE_HEX
    assert verify_podman_image_digest(RAW_IMAGE_HEX, "sha256:" + RAW_IMAGE_HEX) == IMAGE_ID

    with pytest.raises(PlanError, match="does not match"):
        verify_podman_image_digest("0" * 64, IMAGE_ID)

    for bad in ("latest", "sha256:short", "E" * 64, "", None, 123):
        with pytest.raises(PlanError):
            normalize_image_digest(bad)


def test_verify_podman_container_limits_nanocpus_cpuquota_and_contradictions() -> None:
    base_host: dict[str, Any] = {
        "Privileged": False,
        "PidMode": "",
        "UsernsMode": "",
        "Memory": 536870912,
        "MemorySwap": 536870912,
    }
    res = verify_podman_container_limits(
        {**base_host, "NanoCpus": 1500_000_000},
        expected_cpu_millis=1500,
        expected_memory_bytes=536870912,
    )
    assert res["effective_cpu_millis"] == 1500

    res_quota = verify_podman_container_limits(
        {**base_host, "NanoCpus": 0, "CpuQuota": 150000, "CpuPeriod": 100000},
        expected_cpu_millis=1500,
        expected_memory_bytes=536870912,
    )
    assert res_quota["effective_cpu_millis"] == 1500

    res_nondefault = verify_podman_container_limits(
        {**base_host, "NanoCpus": 0, "CpuQuota": 75000, "CpuPeriod": 50000},
        expected_cpu_millis=1500,
        expected_memory_bytes=536870912,
    )
    assert res_nondefault["effective_cpu_millis"] == 1500

    # Contradictory CpuQuota=-1 with positive NanoCpus must fail closed
    with pytest.raises(PlanError, match="contradicts"):
        verify_podman_container_limits(
            {**base_host, "NanoCpus": 1500_000_000, "CpuQuota": -1, "CpuPeriod": 100000},
            expected_cpu_millis=1500,
            expected_memory_bytes=536870912,
        )

    # Positive CpuQuota with zero CpuPeriod alongside positive NanoCpus fails closed
    with pytest.raises(PlanError, match="positive CpuPeriod"):
        verify_podman_container_limits(
            {**base_host, "NanoCpus": 1500_000_000, "CpuQuota": 150000, "CpuPeriod": 0},
            expected_cpu_millis=1500,
            expected_memory_bytes=536870912,
        )

    # Mismatched CpuQuota/CpuPeriod refuses
    with pytest.raises(PlanError, match="CpuQuota/CpuPeriod"):
        verify_podman_container_limits(
            {**base_host, "NanoCpus": 0, "CpuQuota": 100000, "CpuPeriod": 100000},
            expected_cpu_millis=1500,
            expected_memory_bytes=536870912,
        )

    # Disagreement between NanoCpus and CpuQuota/CpuPeriod refuses
    with pytest.raises(PlanError, match="disagrees"):
        verify_podman_container_limits(
            {**base_host, "NanoCpus": 1500_000_000, "CpuQuota": 50000, "CpuPeriod": 100000},
            expected_cpu_millis=1500,
            expected_memory_bytes=536870912,
        )

    # Missing both CPU limit mechanisms refuses
    with pytest.raises(PlanError, match="missing"):
        verify_podman_container_limits(
            {**base_host, "NanoCpus": 0, "CpuQuota": 0, "CpuPeriod": 0},
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
        )

    # Podman PidMode="private" is isolated and accepted
    res_private_pid = verify_podman_container_limits(
        {**base_host, "PidMode": "private", "NanoCpus": 1000_000_000},
        expected_cpu_millis=1000,
        expected_memory_bytes=536870912,
    )
    assert res_private_pid["effective_cpu_millis"] == 1000

    # Privileged, host/shared PidMode, and host UsernsMode refuse
    with pytest.raises(PlanError, match="privileged"):
        verify_podman_container_limits(
            {**base_host, "Privileged": True, "NanoCpus": 1000_000_000},
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
        )
    for bad_pid_mode in ("host", "container:other-id", "ns:/proc/1/ns/pid"):
        with pytest.raises(PlanError, match="PidMode"):
            verify_podman_container_limits(
                {**base_host, "PidMode": bad_pid_mode, "NanoCpus": 1000_000_000},
                expected_cpu_millis=1000,
                expected_memory_bytes=536870912,
            )
    with pytest.raises(PlanError, match="user namespace"):
        verify_podman_container_limits(
            {**base_host, "UsernsMode": "host", "NanoCpus": 1000_000_000},
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
        )


def test_verify_podman_volume_identity_and_rootless_socket() -> None:
    vol = podman_volume("example-data")
    ident = verify_podman_volume_identity(vol, require_rootless_storage=True)
    assert ident["Name"] == "example-data"
    assert ident["Options"] == {}

    with pytest.raises(PlanError, match="anonymous"):
        verify_podman_volume_identity({**vol, "Anonymous": True})

    with pytest.raises(PlanError, match="rootless storage custody"):
        verify_podman_volume_identity({**vol, "Mountpoint": "/var/lib/docker/volumes/x/_data"})
    with pytest.raises(PlanError, match="rootless storage custody"):
        verify_podman_volume_identity(
            {**vol, "Mountpoint": "/root/.local/share/containers/storage/volumes/x/_data"}
        )

    with pytest.raises(PlanError, match="rootless container storage"):
        verify_podman_volume_identity({**vol, "Mountpoint": "/srv/example/data"}, require_rootless_storage=True)

    assert verify_rootless_podman_socket(PODMAN_SOCK) == PODMAN_SOCK
    for bad_sock in (
        "/var/run/docker.sock",
        "/run/podman/podman.sock",
        "/run/user/0/podman/podman.sock",
        "relative/podman.sock",
    ):
        with pytest.raises(PlanError):
            verify_rootless_podman_socket(bad_sock)


def test_verify_podman_periphery_readback_selinux_socket_and_non_root_checks() -> None:
    image: dict[str, Any] = {
        "Id": RAW_IMAGE_HEX,
        "Config": {"Env": ["PATH=/usr/bin"], "User": "1000:1000", "Cmd": ["run"], "Entrypoint": []},
    }
    container: dict[str, Any] = {
        "Id": "a" * 64,
        "Image": RAW_IMAGE_HEX,
        "State": {
            "Running": True,
            "Status": "running",
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "Pid": 42,
            "StartedAt": "2026-06-01T00:00:00Z",
        },
        "Config": {
            "Image": IMAGE,
            "User": "1000:1000",
            "Env": ["PATH=/usr/bin"],
            "Cmd": ["run"],
            "Entrypoint": [],
            "Tty": False,
            "Labels": {
                "fleet-manager.owner": "owner-ref",
                "com.docker.compose.project": "example-stack",
                "com.docker.compose.service": "worker",
            },
        },
        "HostConfig": {
            "Privileged": False,
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
            "Memory": 536870912,
            "MemorySwap": 536870912,
            "NanoCpus": 0,
            "CpuQuota": 100000,
            "CpuPeriod": 100000,
            "CapAdd": [],
            "PidMode": "",
            "PortBindings": {},
            "Tmpfs": {},
            "NetworkMode": "example-stack_default",
        },
        "Mounts": [
            {
                "Type": "volume",
                "Name": "home-a",
                "Destination": "/home/vscode",
                "RW": True,
                "Source": "/home/svc-example/.local/share/containers/storage/volumes/home-a/_data",
            },
            {
                "Type": "bind",
                "Destination": "/app/config/settings.toml",
                "RW": False,
                "Source": "/srv/configs/example-stack/settings.toml",
                "Mode": "ro,Z",
            },
        ],
    }
    res = verify_podman_periphery_readback(
        container,
        image=image,
        expected_image=IMAGE,
        expected_image_id=IMAGE_ID,
        expected_cpu_millis=1000,
        expected_memory_bytes=536870912,
        expected_owner="owner-ref",
        expected_project="example-stack",
        expected_service="worker",
        expected_volumes={
            "/home/vscode": ("home-a", "/home/svc-example/.local/share/containers/storage/volumes/home-a/_data", False),
        },
        podman_socket=PODMAN_SOCK,
        expected_config_mounts={
            "/app/config/settings.toml": ("/srv/configs/example-stack/settings.toml", "Z"),
        },
        periphery={"version": "2.3.4", "docker_connected": True, "public_key": "pub-k"},
        expected_periphery_public_key="pub-k",
        require_non_root_user=True,
    )
    assert res["runtime_engine"] == "podman"
    assert res["effective_cpu_millis"] == 1000

    # Rootful socket refused
    with pytest.raises(PlanError, match="Docker or rootful"):
        verify_podman_periphery_readback(
            container,
            image=image,
            expected_image=IMAGE,
            expected_image_id=IMAGE_ID,
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
            expected_owner="owner-ref",
            expected_project="example-stack",
            expected_service="worker",
            expected_volumes={
                "/home/vscode": ("home-a", "/home/svc-example/.local/share/containers/storage/volumes/home-a/_data", False),
            },
            podman_socket="/run/podman/podman.sock",
            expected_config_mounts={
                "/app/config/settings.toml": ("/srv/configs/example-stack/settings.toml", "Z"),
            },
        )

    # Missing SELinux label on config mount fails closed
    bad_selinux = deepcopy(container)
    bad_mounts = cast(list[dict[str, Any]], bad_selinux["Mounts"])
    bad_mounts[1]["Mode"] = "ro"
    with pytest.raises(PlanError, match="SELinux"):
        verify_podman_periphery_readback(
            bad_selinux,
            image=image,
            expected_image=IMAGE,
            expected_image_id=IMAGE_ID,
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
            expected_owner="owner-ref",
            expected_project="example-stack",
            expected_service="worker",
            expected_volumes={
                "/home/vscode": ("home-a", "/home/svc-example/.local/share/containers/storage/volumes/home-a/_data", False),
            },
            podman_socket=PODMAN_SOCK,
            expected_config_mounts={
                "/app/config/settings.toml": ("/srv/configs/example-stack/settings.toml", "Z"),
            },
        )


def test_podman_compat_api_fixture_bridge_network_private_pid_and_runtime_env() -> None:
    """Representative Podman 5.x Docker-compat inspect payload passes while drift fails closed."""
    container_id = "ab12cd34ef56" + "0" * 52
    image: dict[str, Any] = {
        "Id": RAW_IMAGE_HEX,
        "Config": {"Env": ["APP_ROLE=worker"], "User": "1000:1000", "Cmd": ["run"], "Entrypoint": []},
    }
    podman_container: dict[str, Any] = {
        "Id": container_id,
        "Image": RAW_IMAGE_HEX,
        "State": {
            "Running": True,
            "Status": "running",
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "Pid": 55,
            "StartedAt": "2026-06-01T00:00:00Z",
        },
        "Config": {
            "Hostname": "ab12cd34ef56",
            "Image": IMAGE,
            "User": "1000:1000",
            "Env": [
                "APP_ROLE=worker",
                "container=podman",
                "HOSTNAME=ab12cd34ef56",
                "HOME=/home/svc-example",
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            ],
            "Cmd": ["run"],
            "Entrypoint": [],
            "Tty": False,
            "Labels": {
                "fleet-manager.owner": "owner-ref",
                "com.docker.compose.project": "example-stack",
                "com.docker.compose.service": "worker",
            },
        },
        "HostConfig": {
            "Privileged": False,
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
            "Memory": 536870912,
            "MemorySwap": 536870912,
            "NanoCpus": 0,
            "CpuQuota": 100000,
            "CpuPeriod": 100000,
            "CapAdd": [],
            "PidMode": "private",
            "PortBindings": {},
            "Tmpfs": {},
            "NetworkMode": "bridge",
        },
        "NetworkSettings": {
            "Networks": {
                "example-stack_default": {"NetworkID": "net-1"},
            },
        },
        "Mounts": [
            {
                "Type": "volume",
                "Name": "home-a",
                "Destination": "/home/vscode",
                "RW": True,
                "Source": "/home/svc-example/.local/share/containers/storage/volumes/home-a/_data",
            },
        ],
    }
    expected_vols = {
        "/home/vscode": ("home-a", "/home/svc-example/.local/share/containers/storage/volumes/home-a/_data", False),
    }

    res = verify_podman_periphery_readback(
        podman_container,
        image=image,
        expected_image=IMAGE,
        expected_image_id=IMAGE_ID,
        expected_cpu_millis=1000,
        expected_memory_bytes=536870912,
        expected_owner="owner-ref",
        expected_project="example-stack",
        expected_service="worker",
        expected_volumes=expected_vols,
        podman_socket=PODMAN_SOCK,
    )
    assert res["effective_cpu_millis"] == 1000

    # Non-default PATH injected when the image omits PATH fails closed (executable search-path drift)
    for bad_path in ("PATH=/workspaces/bin", "PATH=/usr/bin", "PATH=/tmp:/usr/bin"):
        drifted = deepcopy(podman_container)
        drifted["Config"]["Env"] = [
            "APP_ROLE=worker",
            "container=podman",
            "HOSTNAME=ab12cd34ef56",
            "HOME=/home/svc-example",
            bad_path,
        ]
        with pytest.raises(PlanError, match="image configuration changed"):
            verify_podman_periphery_readback(
                drifted,
                image=image,
                expected_image=IMAGE,
                expected_image_id=IMAGE_ID,
                expected_cpu_millis=1000,
                expected_memory_bytes=536870912,
                expected_owner="owner-ref",
                expected_project="example-stack",
                expected_service="worker",
                expected_volumes=expected_vols,
                podman_socket=PODMAN_SOCK,
            )

    # NetworkMode="bridge" MUST fail closed when NetworkSettings has extra/wrong/missing networks
    bad_network_cases: tuple[dict[str, dict[str, Any]] | None, ...] = (
        None,
        {},
        {"foreign_default": {}},
        {"example-stack_default": {}, "extra_net": {}},
    )
    for bad_networks in bad_network_cases:
        bad_net = deepcopy(podman_container)
        if bad_networks is None:
            bad_net.pop("NetworkSettings")
        else:
            bad_net["NetworkSettings"] = {"Networks": bad_networks}
        with pytest.raises(PlanError, match="network attachment"):
            verify_podman_periphery_readback(
                bad_net,
                image=image,
                expected_image=IMAGE,
                expected_image_id=IMAGE_ID,
                expected_cpu_millis=1000,
                expected_memory_bytes=536870912,
                expected_owner="owner-ref",
                expected_project="example-stack",
                expected_service="worker",
                expected_volumes=expected_vols,
                podman_socket=PODMAN_SOCK,
            )

    # Host / none network modes still refused
    for bad_mode in ("host", "none"):
        bad_mode_ctr = deepcopy(podman_container)
        bad_mode_ctr["HostConfig"]["NetworkMode"] = bad_mode
        with pytest.raises(PlanError, match="runtime policy"):
            verify_podman_periphery_readback(
                bad_mode_ctr,
                image=image,
                expected_image=IMAGE,
                expected_image_id=IMAGE_ID,
                expected_cpu_millis=1000,
                expected_memory_bytes=536870912,
                expected_owner="owner-ref",
                expected_project="example-stack",
                expected_service="worker",
                expected_volumes=expected_vols,
                podman_socket=PODMAN_SOCK,
            )

    # Arbitrary extra env var, wrong container value, or mismatched HOSTNAME fail closed
    for bad_env_entry in ("INJECTED=1", "container=lxc", "HOSTNAME=wronghost123"):
        bad_env_ctr = deepcopy(podman_container)
        base_env = [e for e in bad_env_ctr["Config"]["Env"] if not e.startswith(bad_env_entry.split("=")[0] + "=")]
        base_env.append(bad_env_entry)
        bad_env_ctr["Config"]["Env"] = base_env
        with pytest.raises(PlanError, match="image configuration changed"):
            verify_podman_periphery_readback(
                bad_env_ctr,
                image=image,
                expected_image=IMAGE,
                expected_image_id=IMAGE_ID,
                expected_cpu_millis=1000,
                expected_memory_bytes=536870912,
                expected_owner="owner-ref",
                expected_project="example-stack",
                expected_service="worker",
                expected_volumes=expected_vols,
                podman_socket=PODMAN_SOCK,
            )


def test_companion_service_spec_canonicalizes_raw_hex_image_id() -> None:
    raw_hex = "2" * 64
    comp = CompanionServiceSpec(
        name="metrics-relay",
        image=COMP_IMAGE_A,
        image_id=raw_hex,
        cpu_millis=250,
        memory_bytes=134217728,
    )
    assert comp.image_id == "sha256:" + raw_hex
    assert comp.as_dict()["image_id"] == "sha256:" + raw_hex


def test_spec_validation_refuses_interpolation_unsafe_mounts_secrets_and_missing_records() -> None:
    sample_vol_bytes = canonical(podman_volume("cache-a"))

    # VolumeMountSpec requires canonical volume_record bytes
    with pytest.raises(PlanError, match="InspectVolume"):
        VolumeMountSpec(name="cache-a", mount_path="/data/cache", volume_record=b"")
    with pytest.raises(PlanError, match="host-sensitive"):
        VolumeMountSpec(name="bad-vol", mount_path="/etc/app", volume_record=canonical(podman_volume("bad-vol")))
    with pytest.raises(PlanError, match="retention"):
        VolumeMountSpec(
            name="cache-a", mount_path="/data/cache",
            volume_record=sample_vol_bytes, retention="delete-on-remove",
        )

    # ConfigMountSpec requires approved_root containment, target-host materialization, and refuses sensitive segments
    valid_mat = config_materialization("/srv/configs/example-stack/app.toml")
    with pytest.raises(PlanError, match="read-only"):
        ConfigMountSpec(
            source_path="/srv/configs/example-stack/app.toml",
            target_path="/app/app.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=valid_mat,
            read_only=False,
        )
    # Missing / empty materialization_record, symlink_free=False, or symlink escaping approved_root refused
    with pytest.raises(PlanError, match="materialization_record"):
        ConfigMountSpec(
            source_path="/srv/configs/example-stack/app.toml",
            target_path="/app/app.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=b"",
        )
    with pytest.raises(PlanError, match="symlink_free"):
        ConfigMountSpec(
            source_path="/srv/configs/example-stack/app.toml",
            target_path="/app/app.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(
                "/srv/configs/example-stack/app.toml", symlink_free=False,
            ),
        )
    with pytest.raises(PlanError, match="secret|escapes|differs"):
        ConfigMountSpec(
            source_path="/srv/configs/example-stack/app.toml",
            target_path="/app/app.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(
                "/srv/configs/example-stack/app.toml",
                real_path="/home/svc-example/.aws/credentials",
            ),
        )
    with pytest.raises(PlanError, match="escapes|differs"):
        ConfigMountSpec(
            source_path="/srv/configs/example-stack/app.toml",
            target_path="/app/app.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(
                "/srv/configs/example-stack/app.toml",
                real_path="/srv/other-stack/app.toml",
            ),
        )
    # Outside or equal to approved_root refused
    with pytest.raises(PlanError, match="strictly inside approved_root"):
        ConfigMountSpec(
            source_path="/srv/other-stack/app.toml",
            target_path="/app/app.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization("/srv/other-stack/app.toml"),
        )
    with pytest.raises(PlanError, match="strictly inside approved_root"):
        ConfigMountSpec(
            source_path=APPROVED_CONFIG_ROOT,
            target_path="/app/app.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(APPROVED_CONFIG_ROOT),
        )
    # /run, /run/user, and /var/run forbidden as approved_root or source_path
    for run_root, run_src in (
        ("/run/user/1000/podman", "/run/user/1000/podman/config.toml"),
        ("/run/user/1000/app", "/run/user/1000/app/config.toml"),
        ("/run/app", "/run/app/config.toml"),
        ("/var/run/app", "/var/run/app/config.toml"),
    ):
        with pytest.raises(PlanError, match="forbidden host root"):
            ConfigMountSpec(
                source_path=run_src,
                target_path="/app/config.toml",
                approved_root=run_root,
                materialization_record=config_materialization(run_src, approved_root=run_root),
            )

    for bad_source in (
        "/srv/configs/example-stack/.env",
        "/srv/configs/example-stack/.env.prod",
        "/srv/configs/example-stack/tls.key",
        "/srv/configs/example-stack/cert.pem",
        "/srv/configs/example-stack/.ssh/config",
        "/srv/configs/example-stack/.aws/config",
        "/srv/configs/example-stack/.azure/profile.json",
        "/srv/configs/example-stack/.gnupg/gpg.conf",
        "/srv/configs/example-stack/.kube/config",
        "/srv/configs/example-stack/.agent-vault/db",
        "/srv/configs/example-stack/.copilot/config.json",
        "/srv/configs/example-stack/secrets/app.toml",
        "/srv/configs/example-stack/keys/signing.json",
    ):
        with pytest.raises(PlanError):
            ConfigMountSpec(
                source_path=bad_source,
                target_path="/app/config.toml",
                approved_root=APPROVED_CONFIG_ROOT,
                materialization_record=config_materialization(bad_source),
            )

    # CompanionServiceSpec refuses mutable tag, secret env vars, AND '$' Compose interpolation
    with pytest.raises(PlanError, match="immutable"):
        CompanionServiceSpec(
            name="sidecar",
            image="example.invalid/sidecar:latest",
            image_id=COMP_IMAGE_A_ID,
            cpu_millis=250,
            memory_bytes=134217728,
        )
    for interp_val in ("${PASSWORD}", "$HOME/data", "prefix-$$FOO"):
        with pytest.raises(PlanError, match="interpolation"):
            CompanionServiceSpec(
                name="sidecar",
                image=COMP_IMAGE_A,
                image_id=COMP_IMAGE_A_ID,
                cpu_millis=250,
                memory_bytes=134217728,
                environment=(("APP_MODE", interp_val),),
            )
    for bad_env in (
        (("DB_PASSWORD", "hunter2"),),
        (("API_KEY", "not-allowed"),),
        (("JWT_SECRET", "s3cr3t"),),
        (("APP_URL", "postgres://user:pass@db.invalid:5432/app"),),
        (("APP_NOTE", "ghp_1234567890abcdef1234567890"),),
    ):
        with pytest.raises(PlanError, match="secret"):
            CompanionServiceSpec(
                name="sidecar",
                image=COMP_IMAGE_A,
                image_id=COMP_IMAGE_A_ID,
                cpu_millis=250,
                memory_bytes=134217728,
                environment=bad_env,
            )


def test_podman_multi_container_extra_volumes_and_config_mounts_end_to_end(
    tmp_path: Path, harness: Any,
) -> None:
    backend = _PodmanBackend()
    with protocol(backend) as endpoint:
        base_backend = _new_backend()
        base_rig = _new_rig(tmp_path, harness, base_backend, endpoint)
        base_rig.backend = backend
        base_rig.owner.current_projects = lambda _sel: KomodoProjectCensus(
            digest(server_identity(backend.server)),
            backend.native_projects,
            harness.clock.value,
            harness.clock.value + 5,
        )
        extra_vol = VolumeMountSpec(
            name="cache-a",
            mount_path="/var/cache/example",
            volume_record=canonical(backend.volumes["cache-a"]),
            read_only=False,
            retention="preserve-on-delete",
        )
        cfg_mount = ConfigMountSpec(
            source_path="/srv/configs/example-stack/app.toml",
            target_path="/app/config/app.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization("/srv/configs/example-stack/app.toml"),
            read_only=True,
            selinux_mode="Z",
        )
        comp_a = CompanionServiceSpec(
            name="metrics-relay",
            image=COMP_IMAGE_A,
            image_id=COMP_IMAGE_A_ID,
            cpu_millis=500,
            memory_bytes=268435456,
            depends_on=("worker",),
            environment=(("LOG_LEVEL", "info"),),
            volumes=(
                VolumeMountSpec(
                    name="sidecar-data",
                    mount_path="/data/metrics",
                    volume_record=canonical(backend.volumes["sidecar-data"]),
                    read_only=False,
                ),
            ),
        )
        comp_b = CompanionServiceSpec(
            name="health-probe",
            image=COMP_IMAGE_B,
            image_id=COMP_IMAGE_B_ID,
            cpu_millis=250,
            memory_bytes=134217728,
            depends_on=("metrics-relay",),
        )
        base_rig.selected = replace(
            base_rig.selected,
            runtime_engine="podman",
            podman_socket=PODMAN_SOCK,
            engine_observation=podman_engine_observation(),
            home_volume=canonical(backend.volumes["home-a"]),
            workspace_volume=canonical(backend.volumes["workspace-a"]),
            image_id=RAW_IMAGE_HEX,
            extra_volumes=(extra_vol,),
            config_mounts=(cfg_mount,),
            companion_services=(comp_a, comp_b),
        )
        # Mutating an extra volume's CreatedAt or a config materialization sha256 MUST change deployment_digest
        mutated_cache = {**backend.volumes["cache-a"], "CreatedAt": "2026-07-01T00:00:00Z"}
        alt_selection = replace(
            base_rig.selected,
            extra_volumes=(replace(extra_vol, volume_record=canonical(mutated_cache)),),
        )
        assert alt_selection.deployment_digest != base_rig.selected.deployment_digest
        alt_cfg_selection = replace(
            base_rig.selected,
            config_mounts=(
                replace(
                    cfg_mount,
                    materialization_record=config_materialization(
                        "/srv/configs/example-stack/app.toml", sha256="b" * 64,
                    ),
                ),
            ),
        )
        assert alt_cfg_selection.deployment_digest != base_rig.selected.deployment_digest

        base_rig.admit_selection()
        compose = base_rig.selected.compose()
        assert set(compose["services"]) == {"worker", "metrics-relay", "health-probe"}
        assert compose["services"]["metrics-relay"]["depends_on"] == ["worker"]
        assert compose["services"]["health-probe"]["depends_on"] == ["metrics-relay"]

        receipt = base_rig.run()
        assert receipt.to_dict()["status"] == "succeeded"
        # Verify InspectVolume ran for extra and companion volumes too
        inspected_volumes = {
            body["volume"] for path, body in backend.calls if path == "/read/InspectVolume"
        }
        assert {"home-a", "workspace-a", "cache-a", "sidecar-data"} <= inspected_volumes


def test_extra_volume_drift_refuses_before_any_write(tmp_path: Path, harness: Any) -> None:
    backend = _PodmanBackend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, _new_backend(), endpoint)
        rig.backend = backend
        rig.owner.current_projects = lambda _sel: KomodoProjectCensus(
            digest(server_identity(backend.server)),
            backend.native_projects,
            harness.clock.value,
            harness.clock.value + 5,
        )
        extra_vol = VolumeMountSpec(
            name="cache-a",
            mount_path="/var/cache/example",
            volume_record=canonical(backend.volumes["cache-a"]),
        )
        rig.selected = replace(
            rig.selected,
            runtime_engine="podman",
            podman_socket=PODMAN_SOCK,
            engine_observation=podman_engine_observation(),
            home_volume=canonical(backend.volumes["home-a"]),
            workspace_volume=canonical(backend.volumes["workspace-a"]),
            image_id=RAW_IMAGE_HEX,
            extra_volumes=(extra_vol,),
        )
        rig.admit_selection()
        # Server reports a replaced extra volume before deploy
        backend.volumes["cache-a"]["CreatedAt"] = "2026-09-09T00:00:00Z"
        with pytest.raises(PlanError, match="persistent volume changed"):
            rig.run()
        assert backend.writes == []


def test_podman_engine_observation_validation_and_live_periphery_key_binding() -> None:
    obs = podman_engine_observation()
    verified = verify_podman_engine_observation(
        obs, expected_socket=PODMAN_SOCK, expected_server_public_key="existing-physical-server-key",
    )
    assert verified["rootless"] is True
    assert verified["uid"] == 1000

    # Missing, non-podman, rootful, root UID, mismatched socket/uid, and wrong pubkey fail closed
    with pytest.raises(PlanError, match="engine_observation"):
        verify_podman_engine_observation(None, expected_socket=PODMAN_SOCK)
    with pytest.raises(PlanError, match="engine='podman'"):
        verify_podman_engine_observation(
            podman_engine_observation(engine="docker"), expected_socket=PODMAN_SOCK,
        )
    with pytest.raises(PlanError, match="rootless=True"):
        verify_podman_engine_observation(
            podman_engine_observation(rootless=False), expected_socket=PODMAN_SOCK,
        )
    with pytest.raises(PlanError, match="non-root user UID"):
        verify_podman_engine_observation(
            podman_engine_observation(uid=0), expected_socket=PODMAN_SOCK,
        )
    with pytest.raises(PlanError, match="differs from selected podman_socket"):
        verify_podman_engine_observation(
            podman_engine_observation(uid=2000, socket=PODMAN_SOCK), expected_socket=PODMAN_SOCK,
        )
    with pytest.raises(PlanError, match="differs from live Periphery identity"):
        verify_podman_engine_observation(
            obs, expected_socket=PODMAN_SOCK, expected_server_public_key="rotated-other-key",
        )


@pytest.mark.parametrize("companion_stopped", [False, True])
def test_incumbent_checks_all_companion_services_before_skipping_deploy(
    tmp_path: Path, harness: Any, companion_stopped: bool,
) -> None:
    backend = _PodmanBackend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, _new_backend(), endpoint)
        rig.backend = backend
        comp_a = CompanionServiceSpec(
            name="metrics-relay",
            image=COMP_IMAGE_A,
            image_id=COMP_IMAGE_A_ID,
            cpu_millis=500,
            memory_bytes=268435456,
            depends_on=("worker",),
        )
        base_selected = replace(
            rig.selected,
            runtime_engine="podman",
            podman_socket=PODMAN_SOCK,
            engine_observation=podman_engine_observation(),
            home_volume=canonical(backend.volumes["home-a"]),
            workspace_volume=canonical(backend.volumes["workspace-a"]),
            image_id=RAW_IMAGE_HEX,
            companion_services=(comp_a,),
        )
        backend.selected = base_selected
        backend.stack = {
            "_id": {"$oid": STACK},
            "name": "worker-stack",
            "template": False,
            "config": base_selected.config(),
            "info": {},
        }
        backend.build_podman_containers(base_selected)
        if companion_stopped:
            backend.containers_by_service["metrics-relay"]["State"]["Running"] = False
            backend.containers_by_service["metrics-relay"]["State"]["Status"] = "exited"

        rig.selected = replace(
            base_selected,
            stack_id=STACK,
            previous_config=canonical(backend.stack["config"]),
            previous_container=native_fingerprint(backend.containers_by_service["worker"]),
        )
        rig.admit_selection()
        receipt = rig.run()
        assert receipt.to_dict()["status"] == "succeeded"
        write_paths = [path for path, _ in backend.writes]
        if companion_stopped:
            assert write_paths == ["/execute/DeployStack"]
        else:
            assert write_paths == []


def test_companion_dag_cycle_overlapping_mounts_and_socket_refusals(
    tmp_path: Path, harness: Any,
) -> None:
    backend = _new_backend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, backend, endpoint)

        # Podman selection without podman_socket or engine_observation refused; Docker refuses both
        with pytest.raises(PlanError, match="podman_socket"):
            replace(rig.selected, runtime_engine="podman", podman_socket=None)
        with pytest.raises(PlanError, match="engine_observation"):
            replace(
                rig.selected,
                runtime_engine="podman",
                podman_socket=PODMAN_SOCK,
                engine_observation=None,
            )
        with pytest.raises(PlanError, match="Docker workload cannot supply"):
            replace(rig.selected, runtime_engine="docker", podman_socket=PODMAN_SOCK)
        with pytest.raises(PlanError, match="Docker workload cannot supply"):
            replace(
                rig.selected,
                runtime_engine="docker",
                engine_observation=podman_engine_observation(),
            )

        # Cycle: sidecar-a -> sidecar-b -> sidecar-a
        cyc_a = CompanionServiceSpec(
            name="sidecar-a", image=COMP_IMAGE_A, image_id=COMP_IMAGE_A_ID,
            cpu_millis=250, memory_bytes=134217728, depends_on=("sidecar-b",),
        )
        cyc_b = CompanionServiceSpec(
            name="sidecar-b", image=COMP_IMAGE_B, image_id=COMP_IMAGE_B_ID,
            cpu_millis=250, memory_bytes=134217728, depends_on=("sidecar-a",),
        )
        with pytest.raises(PlanError, match="cycle"):
            replace(rig.selected, companion_services=(cyc_a, cyc_b))

        # > 4 companions refused
        too_many = tuple(
            CompanionServiceSpec(
                name=f"comp-{i}", image=COMP_IMAGE_A, image_id=COMP_IMAGE_A_ID,
                cpu_millis=200, memory_bytes=134217728,
            )
            for i in range(5)
        )
        with pytest.raises(PlanError, match="at most 4"):
            replace(rig.selected, companion_services=too_many)

        # Exact duplicate AND nested/overlapping mount targets refused
        extra_rec = canonical({
            "Name": "extra-a", "Driver": "local", "Scope": "local", "Options": {},
            "CreatedAt": "2026-01-01T00:00:00Z", "Mountpoint": "/data/extra-a",
            "Labels": {}, "ClusterVolume": None,
        })
        with pytest.raises(PlanError, match="non-overlapping"):
            replace(
                rig.selected,
                extra_volumes=(VolumeMountSpec(name="extra-a", mount_path="/workspaces", volume_record=extra_rec),),
            )
        with pytest.raises(PlanError, match="non-overlapping"):
            replace(
                rig.selected,
                extra_volumes=(VolumeMountSpec(name="extra-a", mount_path="/workspaces/sub", volume_record=extra_rec),),
            )
        app_mat = config_materialization("/srv/configs/example-stack/app.toml")
        with pytest.raises(PlanError, match="non-overlapping"):
            replace(
                rig.selected,
                extra_volumes=(VolumeMountSpec(name="extra-a", mount_path="/app/config", volume_record=extra_rec),),
                config_mounts=(
                    ConfigMountSpec(
                        source_path="/srv/configs/example-stack/app.toml",
                        target_path="/app/config/app.toml",
                        approved_root=APPROVED_CONFIG_ROOT,
                        materialization_record=app_mat,
                    ),
                ),
            )

        # Invalid runtime_engine refused
        with pytest.raises(PlanError, match="runtime_engine"):
            replace(rig.selected, runtime_engine="containerd")

        # trusted_systemd=True reserves /run and /run/lock against extra volumes and config mounts
        for reserved_target in ("/run", "/run/lock", "/run/app", "/run/lock/state"):
            with pytest.raises(PlanError, match="non-overlapping"):
                replace(
                    rig.selected,
                    trusted_systemd=True,
                    extra_volumes=(
                        VolumeMountSpec(name="extra-a", mount_path=reserved_target, volume_record=extra_rec),
                    ),
                )
            with pytest.raises(PlanError, match="non-overlapping"):
                replace(
                    rig.selected,
                    trusted_systemd=True,
                    config_mounts=(
                        ConfigMountSpec(
                            source_path="/srv/configs/example-stack/app.toml",
                            target_path=reserved_target,
                            approved_root=APPROVED_CONFIG_ROOT,
                            materialization_record=app_mat,
                        ),
                    ),
                )
        # Without trusted_systemd, non-system /run/app target remains allowed
        allowed_non_systemd = replace(
            rig.selected,
            trusted_systemd=False,
            config_mounts=(
                ConfigMountSpec(
                    source_path="/srv/configs/example-stack/app.toml",
                    target_path="/run/app/app.toml",
                    approved_root=APPROVED_CONFIG_ROOT,
                    materialization_record=app_mat,
                ),
            ),
        )
        assert allowed_non_systemd.config_mounts[0].target_path == "/run/app/app.toml"

        # Shared or overlapping config sources across services refuse private ':Z', allow ':z'/'none'
        primary_private_cfg = ConfigMountSpec(
            source_path="/srv/configs/example-stack/shared",
            target_path="/app/shared",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization("/srv/configs/example-stack/shared"),
            selinux_mode="Z",
        )
        companion_overlap_cfg = ConfigMountSpec(
            source_path="/srv/configs/example-stack/shared/app.toml",
            target_path="/sidecar/app.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization("/srv/configs/example-stack/shared/app.toml"),
            selinux_mode="z",
        )
        comp_sharing = CompanionServiceSpec(
            name="sidecar-cfg",
            image=COMP_IMAGE_A,
            image_id=COMP_IMAGE_A_ID,
            cpu_millis=250,
            memory_bytes=134217728,
            config_mounts=(companion_overlap_cfg,),
        )
        with pytest.raises(PlanError, match="shared selinux_mode"):
            replace(
                rig.selected,
                config_mounts=(primary_private_cfg,),
                companion_services=(comp_sharing,),
            )
        # Switching primary to shared ':z' succeeds
        primary_shared_cfg = replace(primary_private_cfg, selinux_mode="z")
        valid_shared = replace(
            rig.selected,
            config_mounts=(primary_shared_cfg,),
            companion_services=(comp_sharing,),
        )
        assert len(valid_shared.companion_services) == 1


def test_docker_config_mount_verifier_enforces_exact_selinux_mode() -> None:
    image: dict[str, Any] = {
        "Id": IMAGE_ID,
        "Config": {"Env": ["PATH=/usr/bin"], "User": "", "Cmd": ["run"], "Entrypoint": []},
    }
    base_container: dict[str, Any] = {
        "Id": "d" * 64,
        "Image": IMAGE_ID,
        "State": {
            "Running": True,
            "Status": "running",
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "Pid": 11,
            "StartedAt": "2026-06-01T00:00:00Z",
        },
        "Config": {
            "Image": IMAGE,
            "User": "",
            "Env": ["PATH=/usr/bin"],
            "Cmd": ["run"],
            "Entrypoint": [],
            "Tty": False,
            "Labels": {
                "fleet-manager.owner": "owner-ref",
                "com.docker.compose.project": "example-stack",
                "com.docker.compose.service": "worker",
            },
        },
        "HostConfig": {
            "Privileged": False,
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
            "Memory": 536870912,
            "MemorySwap": 536870912,
            "NanoCpus": 1000_000_000,
            "CapAdd": None,
            "PidMode": "",
            "PortBindings": {},
            "Tmpfs": {},
            "NetworkMode": "example-stack_default",
        },
        "Mounts": [
            {
                "Type": "bind",
                "Destination": "/app/config/app.toml",
                "RW": False,
                "Source": "/srv/configs/example-stack/app.toml",
                "Mode": "ro,Z",
            },
        ],
    }

    # Exact matching labels pass
    for requested, inspected_mode in (("Z", "ro,Z"), ("z", "ro,z"), ("none", "ro")):
        ctr = deepcopy(base_container)
        cast(list[dict[str, Any]], ctr["Mounts"])[0]["Mode"] = inspected_mode
        verify_docker_service_container(
            ctr,
            image=image,
            expected_image=IMAGE,
            expected_image_id=IMAGE_ID,
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
            expected_owner="owner-ref",
            expected_project="example-stack",
            expected_service="worker",
            expected_volumes={},
            expected_config_mounts={
                "/app/config/app.toml": ("/srv/configs/example-stack/app.toml", requested),
            },
        )

    # Missing or opposite labels fail closed
    for requested, bad_mode in (("Z", "ro"), ("Z", "ro,z"), ("z", "ro"), ("z", "ro,Z"), ("none", "ro,Z")):
        ctr = deepcopy(base_container)
        cast(list[dict[str, Any]], ctr["Mounts"])[0]["Mode"] = bad_mode
        with pytest.raises(PlanError, match="SELinux"):
            verify_docker_service_container(
                ctr,
                image=image,
                expected_image=IMAGE,
                expected_image_id=IMAGE_ID,
                expected_cpu_millis=1000,
                expected_memory_bytes=536870912,
                expected_owner="owner-ref",
                expected_project="example-stack",
                expected_service="worker",
                expected_volumes={},
                expected_config_mounts={
                    "/app/config/app.toml": ("/srv/configs/example-stack/app.toml", requested),
                },
            )


@pytest.mark.parametrize(
    "bad_user",
    [
        "",
        "   ",
        ":1000",
        " :1000",
        "0",
        "00",
        "000",
        "0:0",
        "0:1000",
        "00:1000",
        "000:1000",
        "+0:1000",
        "root",
        "ROOT",
        "root:root",
        "root:1000",
        "Root:1000",
    ],
)
def test_verify_podman_non_root_user_rejects_all_uid_zero_and_empty_specs(bad_user: str) -> None:
    image: dict[str, Any] = {
        "Id": RAW_IMAGE_HEX,
        "Config": {"Env": ["PATH=/usr/bin"], "User": bad_user, "Cmd": ["run"], "Entrypoint": []},
    }
    container: dict[str, Any] = {
        "Id": "a" * 64,
        "Image": RAW_IMAGE_HEX,
        "State": {
            "Running": True,
            "Status": "running",
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "Pid": 42,
            "StartedAt": "2026-06-01T00:00:00Z",
        },
        "Config": {
            "Image": IMAGE,
            "User": bad_user,
            "Env": ["PATH=/usr/bin"],
            "Cmd": ["run"],
            "Entrypoint": [],
            "Tty": False,
            "Labels": {
                "fleet-manager.owner": "owner-ref",
                "com.docker.compose.project": "example-stack",
                "com.docker.compose.service": "worker",
            },
        },
        "HostConfig": {
            "Privileged": False,
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
            "Memory": 536870912,
            "MemorySwap": 536870912,
            "NanoCpus": 0,
            "CpuQuota": 100000,
            "CpuPeriod": 100000,
            "CapAdd": [],
            "PidMode": "",
            "PortBindings": {},
            "Tmpfs": {},
            "NetworkMode": "example-stack_default",
        },
        "Mounts": [],
    }
    with pytest.raises(PlanError, match="non-root user"):
        verify_podman_periphery_readback(
            container,
            image=image,
            expected_image=IMAGE,
            expected_image_id=IMAGE_ID,
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
            expected_owner="owner-ref",
            expected_project="example-stack",
            expected_service="worker",
            expected_volumes={},
            podman_socket=PODMAN_SOCK,
            require_non_root_user=True,
        )


@pytest.mark.parametrize(
    "good_user",
    ["1000", "1000:1000", "1000:0", "appuser", "appuser:1000", "0001:1000"],
)
def test_verify_podman_non_root_user_accepts_valid_non_root_specs(good_user: str) -> None:
    image: dict[str, Any] = {
        "Id": RAW_IMAGE_HEX,
        "Config": {"Env": ["PATH=/usr/bin"], "User": good_user, "Cmd": ["run"], "Entrypoint": []},
    }
    container: dict[str, Any] = {
        "Id": "a" * 64,
        "Image": RAW_IMAGE_HEX,
        "State": {
            "Running": True,
            "Status": "running",
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "Pid": 42,
            "StartedAt": "2026-06-01T00:00:00Z",
        },
        "Config": {
            "Image": IMAGE,
            "User": good_user,
            "Env": ["PATH=/usr/bin"],
            "Cmd": ["run"],
            "Entrypoint": [],
            "Tty": False,
            "Labels": {
                "fleet-manager.owner": "owner-ref",
                "com.docker.compose.project": "example-stack",
                "com.docker.compose.service": "worker",
            },
        },
        "HostConfig": {
            "Privileged": False,
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
            "Memory": 536870912,
            "MemorySwap": 536870912,
            "NanoCpus": 0,
            "CpuQuota": 100000,
            "CpuPeriod": 100000,
            "CapAdd": [],
            "PidMode": "",
            "PortBindings": {},
            "Tmpfs": {},
            "NetworkMode": "example-stack_default",
        },
        "Mounts": [],
    }
    res = verify_podman_periphery_readback(
        container,
        image=image,
        expected_image=IMAGE,
        expected_image_id=IMAGE_ID,
        expected_cpu_millis=1000,
        expected_memory_bytes=536870912,
        expected_owner="owner-ref",
        expected_project="example-stack",
        expected_service="worker",
        expected_volumes={},
        podman_socket=PODMAN_SOCK,
        require_non_root_user=True,
    )
    assert res["runtime_engine"] == "podman"


@pytest.mark.parametrize(
    "tamper",
    ["foreign-owner", "unexpected-storage", "foreign-owner-with-stopped-primary", "unexpected-service"],
)
def test_incumbent_companion_verification_failures_propagate_without_deploy(
    tmp_path: Path, harness: Any, tamper: str,
) -> None:
    backend = _PodmanBackend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, _new_backend(), endpoint)
        rig.backend = backend
        comp_a = CompanionServiceSpec(
            name="metrics-relay",
            image=COMP_IMAGE_A,
            image_id=COMP_IMAGE_A_ID,
            cpu_millis=500,
            memory_bytes=268435456,
            depends_on=("worker",),
        )
        base_selected = replace(
            rig.selected,
            runtime_engine="podman",
            podman_socket=PODMAN_SOCK,
            engine_observation=podman_engine_observation(),
            home_volume=canonical(backend.volumes["home-a"]),
            workspace_volume=canonical(backend.volumes["workspace-a"]),
            image_id=RAW_IMAGE_HEX,
            companion_services=(comp_a,),
        )
        backend.selected = base_selected
        backend.stack = {
            "_id": {"$oid": STACK},
            "name": "worker-stack",
            "template": False,
            "config": base_selected.config(),
            "info": {},
        }
        backend.build_podman_containers(base_selected)
        if tamper == "foreign-owner":
            backend.containers_by_service["metrics-relay"]["Config"]["Labels"]["fleet-manager.owner"] = "foreign-owner"
        elif tamper == "unexpected-storage":
            backend.containers_by_service["metrics-relay"]["Mounts"].append({
                "Type": "bind",
                "Destination": "/unexpected/data",
                "RW": True,
                "Source": "/srv/foreign/data",
            })
        elif tamper == "foreign-owner-with-stopped-primary":
            backend.containers_by_service["worker"]["State"]["Running"] = False
            backend.containers_by_service["worker"]["State"]["Status"] = "exited"
            backend.containers_by_service["metrics-relay"]["Config"]["Labels"]["fleet-manager.owner"] = "foreign-owner"
        elif tamper == "unexpected-service":
            backend.containers_by_service["rogue-sidecar"] = deepcopy(backend.containers_by_service["metrics-relay"])

        rig.selected = replace(
            base_selected,
            stack_id=STACK,
            previous_config=canonical(backend.stack["config"]),
            previous_container=native_fingerprint(backend.containers_by_service["worker"]),
        )
        rig.admit_selection()
        with pytest.raises(PlanError):
            rig.run()
        assert backend.writes == []
        assert rig.journal.inspect(rig.request) is None


def test_incumbent_missing_companion_triggers_deploy_while_verifying_present_companions(
    tmp_path: Path, harness: Any,
) -> None:
    backend = _PodmanBackend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, _new_backend(), endpoint)
        rig.backend = backend
        comp_a = CompanionServiceSpec(
            name="metrics-relay",
            image=COMP_IMAGE_A,
            image_id=COMP_IMAGE_A_ID,
            cpu_millis=500,
            memory_bytes=268435456,
            depends_on=("worker",),
        )
        comp_b = CompanionServiceSpec(
            name="log-shipper",
            image=COMP_IMAGE_B,
            image_id=COMP_IMAGE_B_ID,
            cpu_millis=250,
            memory_bytes=134217728,
            depends_on=("worker",),
        )
        base_selected = replace(
            rig.selected,
            runtime_engine="podman",
            podman_socket=PODMAN_SOCK,
            engine_observation=podman_engine_observation(),
            home_volume=canonical(backend.volumes["home-a"]),
            workspace_volume=canonical(backend.volumes["workspace-a"]),
            image_id=RAW_IMAGE_HEX,
            companion_services=(comp_a, comp_b),
        )
        backend.selected = base_selected
        backend.stack = {
            "_id": {"$oid": STACK},
            "name": "worker-stack",
            "template": False,
            "config": base_selected.config(),
            "info": {},
        }
        backend.build_podman_containers(base_selected)
        # Komodo 2.3.4 retains declared service in ListStackServices with container=None
        # while the companion container is absent; InspectStackContainer would fail if called.
        del backend.containers_by_service["metrics-relay"]

        rig.selected = replace(
            base_selected,
            stack_id=STACK,
            previous_config=canonical(backend.stack["config"]),
            previous_container=native_fingerprint(backend.containers_by_service["worker"]),
        )
        rig.admit_selection()
        receipt = rig.run()
        assert receipt.to_dict()["status"] == "succeeded"
        assert [path for path, _ in backend.writes] == ["/execute/DeployStack"]
        deploy_idx = next(
            idx for idx, (path, _) in enumerate(backend.calls) if path == "/execute/DeployStack"
        )
        pre_deploy_inspected = [
            body["service"]
            for path, body in backend.calls[:deploy_idx]
            if path == "/read/InspectStackContainer"
        ]
        # Present companion was verified before deploy; missing companion was NOT inspected before deploy.
        assert "log-shipper" in pre_deploy_inspected
        assert "metrics-relay" not in pre_deploy_inspected


@pytest.mark.parametrize("target_service", ["primary", "companion"])
def test_config_only_update_triggers_recreation_for_primary_and_companion_mounts(
    tmp_path: Path, harness: Any, target_service: str,
) -> None:
    backend = _PodmanBackend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, _new_backend(), endpoint)
        rig.backend = backend

        old_primary_cfg = ConfigMountSpec(
            source_path="/srv/configs/example-stack/worker.toml",
            target_path="/app/config/worker.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(
                "/srv/configs/example-stack/worker.toml", sha256="a" * 64,
            ),
            selinux_mode="Z",
        )
        old_comp_cfg = ConfigMountSpec(
            source_path="/srv/configs/example-stack/relay.toml",
            target_path="/relay/config/relay.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(
                "/srv/configs/example-stack/relay.toml", sha256="c" * 64,
            ),
            selinux_mode="Z",
        )
        old_comp = CompanionServiceSpec(
            name="metrics-relay",
            image=COMP_IMAGE_A,
            image_id=COMP_IMAGE_A_ID,
            cpu_millis=500,
            memory_bytes=268435456,
            depends_on=("worker",),
            config_mounts=(old_comp_cfg,),
        )
        old_selected = replace(
            rig.selected,
            runtime_engine="podman",
            podman_socket=PODMAN_SOCK,
            engine_observation=podman_engine_observation(),
            home_volume=canonical(backend.volumes["home-a"]),
            workspace_volume=canonical(backend.volumes["workspace-a"]),
            image_id=RAW_IMAGE_HEX,
            config_mounts=(old_primary_cfg,),
            companion_services=(old_comp,),
        )
        backend.selected = old_selected
        backend.stack = {
            "_id": {"$oid": STACK},
            "name": "worker-stack",
            "template": False,
            "config": old_selected.config(),
            "info": {},
        }
        backend.build_podman_containers(old_selected)

        # Change ONLY the config materialization sha256 on the targeted service
        if target_service == "primary":
            new_primary_cfg = replace(
                old_primary_cfg,
                materialization_record=config_materialization(
                    "/srv/configs/example-stack/worker.toml", sha256="b" * 64,
                ),
            )
            new_selected_base = replace(old_selected, config_mounts=(new_primary_cfg,))
            affected_name, unaffected_name = "worker", "metrics-relay"
        else:
            new_comp_cfg = replace(
                old_comp_cfg,
                materialization_record=config_materialization(
                    "/srv/configs/example-stack/relay.toml", sha256="d" * 64,
                ),
            )
            new_comp = replace(old_comp, config_mounts=(new_comp_cfg,))
            new_selected_base = replace(old_selected, companion_services=(new_comp,))
            affected_name, unaffected_name = "metrics-relay", "worker"

        old_compose = old_selected.compose()
        new_compose = new_selected_base.compose()
        assert new_compose != old_compose
        assert (
            new_compose["services"][affected_name]["labels"][CONFIG_REVISION_LABEL]
            != old_compose["services"][affected_name]["labels"][CONFIG_REVISION_LABEL]
        )
        assert (
            new_compose["services"][unaffected_name]["labels"][CONFIG_REVISION_LABEL]
            == old_compose["services"][unaffected_name]["labels"][CONFIG_REVISION_LABEL]
        )

        rig.selected = replace(
            new_selected_base,
            stack_id=STACK,
            previous_config=canonical(backend.stack["config"]),
            previous_container=native_fingerprint(backend.containers_by_service["worker"]),
        )
        rig.admit_selection()
        receipt = rig.run()
        assert receipt.to_dict()["status"] == "succeeded"
        assert [path for path, _ in backend.writes] == ["/write/UpdateStack", "/execute/DeployStack"]
        expected_rev = (
            service_config_revision(rig.selected.config_mounts)
            if target_service == "primary"
            else service_config_revision(rig.selected.companion_services[0].config_mounts)
        )
        assert expected_rev is not None
        assert (
            backend.containers_by_service[affected_name]["Config"]["Labels"][CONFIG_REVISION_LABEL]
            == expected_rev
        )


def test_config_revision_incumbent_validation_and_stale_readback_fail_closed(
    tmp_path: Path, harness: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _PodmanBackend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, _new_backend(), endpoint)
        rig.backend = backend

        cfg = ConfigMountSpec(
            source_path="/srv/configs/example-stack/worker.toml",
            target_path="/app/config/worker.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(
                "/srv/configs/example-stack/worker.toml", sha256="a" * 64,
            ),
            selinux_mode="Z",
        )
        base_selected = replace(
            rig.selected,
            runtime_engine="podman",
            podman_socket=PODMAN_SOCK,
            engine_observation=podman_engine_observation(),
            home_volume=canonical(backend.volumes["home-a"]),
            workspace_volume=canonical(backend.volumes["workspace-a"]),
            image_id=RAW_IMAGE_HEX,
            config_mounts=(cfg,),
        )
        backend.selected = base_selected
        backend.build_podman_containers(base_selected)
        fp = native_fingerprint(backend.containers_by_service["worker"])

        # Malformed config-revision label in incumbent previous_config fails closed
        bad_rev_compose = base_selected.compose()
        bad_rev_compose["services"]["worker"]["labels"][CONFIG_REVISION_LABEL] = "not-a-sha256"
        bad_rev_cfg = base_selected.config(contents=canonical(bad_rev_compose).decode() + "\n")
        with pytest.raises(PlanError, match="config revision is invalid"):
            replace(
                base_selected,
                stack_id=STACK,
                previous_config=canonical(bad_rev_cfg),
                previous_container=fp,
            )

        # Foreign owner in incumbent previous_config still fails closed even with valid config revision
        foreign_owner_compose = base_selected.compose()
        foreign_owner_compose["services"]["worker"]["labels"]["fleet-manager.owner"] = "foreign-owner"
        foreign_owner_cfg = base_selected.config(contents=canonical(foreign_owner_compose).decode() + "\n")
        with pytest.raises(PlanError, match="incumbent configuration or storage differs"):
            replace(
                base_selected,
                stack_id=STACK,
                previous_config=canonical(foreign_owner_cfg),
                previous_container=fp,
            )

        # If DeployStack fails to recreate the container with the new config revision label, readback refuses
        stale_container = deepcopy(backend.containers_by_service["worker"])
        backend.stack = {
            "_id": {"$oid": STACK},
            "name": "worker-stack",
            "template": False,
            "config": base_selected.config(),
            "info": {},
        }
        new_cfg = replace(
            cfg,
            materialization_record=config_materialization(
                "/srv/configs/example-stack/worker.toml", sha256="b" * 64,
            ),
        )
        rig.selected = replace(
            base_selected,
            config_mounts=(new_cfg,),
            stack_id=STACK,
            previous_config=canonical(backend.stack["config"]),
            previous_container=fp,
        )
        rig.admit_selection()
        orig_build = backend.build_podman_containers

        def keep_stale_container(selected: KomodoWorkloadSelection) -> None:
            orig_build(selected)
            backend.containers_by_service["worker"] = stale_container

        monkeypatch.setattr(backend, "build_podman_containers", keep_stale_container)
        with pytest.raises(PlanError, match="config revision"):
            rig.run()


@pytest.mark.parametrize(
    ("update_kind", "tamper"),
    [
        ("primary-config-revision", "foreign-owner"),
        ("companion-config-revision", "unexpected-storage"),
        ("companion-image", "foreign-owner"),
        ("companion-image", "unexpected-service"),
    ],
)
def test_config_or_image_update_refuses_companion_drift_before_any_write(
    tmp_path: Path, harness: Any, update_kind: str, tamper: str,
) -> None:
    backend = _PodmanBackend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, _new_backend(), endpoint)
        rig.backend = backend

        old_primary_cfg = ConfigMountSpec(
            source_path="/srv/configs/example-stack/worker.toml",
            target_path="/app/config/worker.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(
                "/srv/configs/example-stack/worker.toml", sha256="a" * 64,
            ),
            selinux_mode="Z",
        )
        old_comp_cfg = ConfigMountSpec(
            source_path="/srv/configs/example-stack/relay.toml",
            target_path="/relay/config/relay.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(
                "/srv/configs/example-stack/relay.toml", sha256="c" * 64,
            ),
            selinux_mode="Z",
        )
        old_comp = CompanionServiceSpec(
            name="metrics-relay",
            image=COMP_IMAGE_A,
            image_id=COMP_IMAGE_A_ID,
            cpu_millis=500,
            memory_bytes=268435456,
            depends_on=("worker",),
            config_mounts=(old_comp_cfg,),
        )
        old_selected = replace(
            rig.selected,
            runtime_engine="podman",
            podman_socket=PODMAN_SOCK,
            engine_observation=podman_engine_observation(),
            home_volume=canonical(backend.volumes["home-a"]),
            workspace_volume=canonical(backend.volumes["workspace-a"]),
            image_id=RAW_IMAGE_HEX,
            config_mounts=(old_primary_cfg,),
            companion_services=(old_comp,),
        )
        backend.selected = old_selected
        backend.stack = {
            "_id": {"$oid": STACK},
            "name": "worker-stack",
            "template": False,
            "config": old_selected.config(),
            "info": {},
        }
        backend.build_podman_containers(old_selected)

        if tamper == "foreign-owner":
            backend.containers_by_service["metrics-relay"]["Config"]["Labels"]["fleet-manager.owner"] = "foreign-owner"
        elif tamper == "unexpected-storage":
            backend.containers_by_service["metrics-relay"]["Mounts"].append({
                "Type": "bind",
                "Destination": "/unexpected/data",
                "RW": True,
                "Source": "/srv/foreign/data",
            })
        elif tamper == "unexpected-service":
            backend.containers_by_service["rogue-sidecar"] = deepcopy(
                backend.containers_by_service["metrics-relay"],
            )

        if update_kind == "primary-config-revision":
            new_primary_cfg = replace(
                old_primary_cfg,
                materialization_record=config_materialization(
                    "/srv/configs/example-stack/worker.toml", sha256="b" * 64,
                ),
            )
            new_selected_base = replace(old_selected, config_mounts=(new_primary_cfg,))
        elif update_kind == "companion-config-revision":
            new_comp_cfg = replace(
                old_comp_cfg,
                materialization_record=config_materialization(
                    "/srv/configs/example-stack/relay.toml", sha256="d" * 64,
                ),
            )
            new_selected_base = replace(
                old_selected,
                companion_services=(replace(old_comp, config_mounts=(new_comp_cfg,)),),
            )
        else:
            new_selected_base = replace(
                old_selected,
                companion_services=(
                    replace(old_comp, image=COMP_IMAGE_B, image_id=COMP_IMAGE_B_ID),
                ),
            )

        assert new_selected_base.config() != backend.stack["config"]
        rig.selected = replace(
            new_selected_base,
            stack_id=STACK,
            previous_config=canonical(backend.stack["config"]),
            previous_container=native_fingerprint(backend.containers_by_service["worker"]),
        )
        rig.admit_selection()
        with pytest.raises(PlanError):
            rig.run()
        assert backend.writes == []
        assert rig.journal.inspect(rig.request) is None


def test_companion_image_update_succeeds_after_incumbent_companion_preflight(
    tmp_path: Path, harness: Any,
) -> None:
    backend = _PodmanBackend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, _new_backend(), endpoint)
        rig.backend = backend

        old_comp = CompanionServiceSpec(
            name="metrics-relay",
            image=COMP_IMAGE_A,
            image_id=COMP_IMAGE_A_ID,
            cpu_millis=500,
            memory_bytes=268435456,
            depends_on=("worker",),
        )
        old_selected = replace(
            rig.selected,
            runtime_engine="podman",
            podman_socket=PODMAN_SOCK,
            engine_observation=podman_engine_observation(),
            home_volume=canonical(backend.volumes["home-a"]),
            workspace_volume=canonical(backend.volumes["workspace-a"]),
            image_id=RAW_IMAGE_HEX,
            companion_services=(old_comp,),
        )
        backend.selected = old_selected
        backend.stack = {
            "_id": {"$oid": STACK},
            "name": "worker-stack",
            "template": False,
            "config": old_selected.config(),
            "info": {},
        }
        backend.build_podman_containers(old_selected)

        new_comp = replace(old_comp, image=COMP_IMAGE_B, image_id=COMP_IMAGE_B_ID)
        rig.selected = replace(
            old_selected,
            companion_services=(new_comp,),
            stack_id=STACK,
            previous_config=canonical(backend.stack["config"]),
            previous_container=native_fingerprint(backend.containers_by_service["worker"]),
        )
        rig.admit_selection()
        receipt = rig.run()
        assert receipt.to_dict()["status"] == "succeeded"
        assert [path for path, _ in backend.writes] == ["/write/UpdateStack", "/execute/DeployStack"]
        assert backend.containers_by_service["metrics-relay"]["Config"]["Image"] == COMP_IMAGE_B


def test_shared_config_source_rejects_conflicting_hashes_and_accepts_identical_hashes(
    tmp_path: Path, harness: Any,
) -> None:
    backend = _new_backend()
    with protocol(backend) as endpoint:
        rig = _new_rig(tmp_path, harness, backend, endpoint)
        shared_source = "/srv/configs/example-stack/shared.toml"

        for selinux_mode in ("z", "none"):
            primary_cfg = ConfigMountSpec(
                source_path=shared_source,
                target_path="/app/config/shared.toml",
                approved_root=APPROVED_CONFIG_ROOT,
                materialization_record=config_materialization(shared_source, sha256="a" * 64),
                selinux_mode=selinux_mode,
            )
            conflicting_comp_cfg = ConfigMountSpec(
                source_path=shared_source,
                target_path="/sidecar/config/shared.toml",
                approved_root=APPROVED_CONFIG_ROOT,
                materialization_record=config_materialization(shared_source, sha256="b" * 64),
                selinux_mode=selinux_mode,
            )
            conflicting_comp = CompanionServiceSpec(
                name="sidecar-cfg",
                image=COMP_IMAGE_A,
                image_id=COMP_IMAGE_A_ID,
                cpu_millis=250,
                memory_bytes=134217728,
                config_mounts=(conflicting_comp_cfg,),
            )
            with pytest.raises(PlanError, match="materialization sha256"):
                replace(
                    rig.selected,
                    config_mounts=(primary_cfg,),
                    companion_services=(conflicting_comp,),
                )

            matching_comp_cfg = ConfigMountSpec(
                source_path=shared_source,
                target_path="/sidecar/config/shared.toml",
                approved_root=APPROVED_CONFIG_ROOT,
                materialization_record=config_materialization(shared_source, sha256="a" * 64),
                selinux_mode=selinux_mode,
            )
            matching_comp = replace(conflicting_comp, config_mounts=(matching_comp_cfg,))
            accepted = replace(
                rig.selected,
                config_mounts=(primary_cfg,),
                companion_services=(matching_comp,),
            )
            assert len(accepted.companion_services) == 1

        # Same-service duplicate source_path with conflicting hashes also rejected
        same_svc_a = ConfigMountSpec(
            source_path=shared_source,
            target_path="/app/config/a.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(shared_source, sha256="a" * 64),
            selinux_mode="z",
        )
        same_svc_b_conflict = ConfigMountSpec(
            source_path=shared_source,
            target_path="/app/config/b.toml",
            approved_root=APPROVED_CONFIG_ROOT,
            materialization_record=config_materialization(shared_source, sha256="b" * 64),
            selinux_mode="z",
        )
        with pytest.raises(PlanError, match="materialization sha256"):
            replace(rig.selected, config_mounts=(same_svc_a, same_svc_b_conflict))

        same_svc_b_match = replace(
            same_svc_b_conflict,
            materialization_record=config_materialization(shared_source, sha256="a" * 64),
        )
        accepted_same_svc = replace(rig.selected, config_mounts=(same_svc_a, same_svc_b_match))
        assert len(accepted_same_svc.config_mounts) == 2


def test_parse_stack_services_handles_komodo_nullable_containers_and_rejects_unexpected() -> None:
    from fleet_manager.komodo_workload_specs import parse_stack_services

    services_with_null = [
        {"stack_id": STACK, "service": "worker", "container": {"id": "a" * 64, "name": "worker-1"}},
        {"stack_id": STACK, "service": "metrics-relay", "container": None},
    ]
    parsed = parse_stack_services(
        services_with_null,
        stack_id=STACK,
        expected_services={"worker", "metrics-relay"},
        require_all_present=False,
    )
    assert parsed == {"worker": True, "metrics-relay": False}

    # Post-deploy readback requires all expected services to have live containers
    with pytest.raises(PlanError, match="service set differs"):
        parse_stack_services(
            services_with_null,
            stack_id=STACK,
            expected_services={"worker", "metrics-relay"},
            require_all_present=True,
        )

    # Unexpected declared service is still rejected even when container is null
    with pytest.raises(PlanError, match="service set differs"):
        parse_stack_services(
            [*services_with_null, {"stack_id": STACK, "service": "rogue", "container": None}],
            stack_id=STACK,
            expected_services={"worker", "metrics-relay"},
            require_all_present=False,
        )


def test_podman_trusted_systemd_accepts_implicit_tty_term_and_rejects_drift() -> None:
    """Podman TTY mode injects TERM=xterm when the image lacks TERM; verifier accepts only that exact case."""
    image_without_term: dict[str, Any] = {
        "Id": RAW_IMAGE_HEX,
        "Config": {"Env": ["PATH=/usr/bin"], "User": "", "Cmd": ["/sbin/init"], "Entrypoint": []},
    }
    base_container: dict[str, Any] = {
        "Id": "f" * 64,
        "Image": RAW_IMAGE_HEX,
        "State": {
            "Running": True,
            "Status": "running",
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "Pid": 77,
            "StartedAt": "2026-06-01T00:00:00Z",
        },
        "Config": {
            "Image": IMAGE,
            "User": "",
            "Env": ["PATH=/usr/bin", "container=docker", "TERM=xterm"],
            "Cmd": ["/sbin/init"],
            "Entrypoint": [],
            "Tty": True,
            "Labels": {
                "fleet-manager.owner": "owner-ref",
                "com.docker.compose.project": "example-stack",
                "com.docker.compose.service": "worker",
            },
        },
        "HostConfig": {
            "Privileged": False,
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
            "Memory": 536870912,
            "MemorySwap": 536870912,
            "NanoCpus": 0,
            "CpuQuota": 100000,
            "CpuPeriod": 100000,
            "CapAdd": ["SYS_ADMIN"],
            "PidMode": "private",
            "PortBindings": {},
            "Tmpfs": {
                "/run": "rw,nosuid,nodev,exec,size=268435456",
                "/run/lock": "rw,nosuid,nodev,exec,size=67108864",
            },
            "NetworkMode": "example-stack_default",
        },
        "Mounts": [],
    }

    # trusted_systemd=True with image lacking TERM accepts Podman's implicit TERM=xterm
    # and Podman 5.4's systemd-generated container_uuid=<first 32 chars of container ID>
    systemd_ctr = deepcopy(base_container)
    systemd_ctr["Config"]["Env"] = [
        "PATH=/usr/bin",
        "container=docker",
        "TERM=xterm",
        f"container_uuid={base_container['Id'][:32]}",
    ]
    res = verify_podman_periphery_readback(
        systemd_ctr,
        image=image_without_term,
        expected_image=IMAGE,
        expected_image_id=IMAGE_ID,
        expected_cpu_millis=1000,
        expected_memory_bytes=536870912,
        expected_owner="owner-ref",
        expected_project="example-stack",
        expected_service="worker",
        expected_volumes={},
        podman_socket=PODMAN_SOCK,
        trusted_systemd=True,
    )
    assert res["runtime_engine"] == "podman"

    # Mismatched container_uuid or container_uuid on non-systemd workloads fails closed
    bad_uuid_ctr = deepcopy(systemd_ctr)
    bad_uuid_ctr["Config"]["Env"] = [
        "PATH=/usr/bin",
        "container=docker",
        "TERM=xterm",
        "container_uuid=" + ("0" * 32),
    ]
    with pytest.raises(PlanError, match="image configuration changed"):
        verify_podman_periphery_readback(
            bad_uuid_ctr,
            image=image_without_term,
            expected_image=IMAGE,
            expected_image_id=IMAGE_ID,
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
            expected_owner="owner-ref",
            expected_project="example-stack",
            expected_service="worker",
            expected_volumes={},
            podman_socket=PODMAN_SOCK,
            trusted_systemd=True,
        )

    # Omitting TERM altogether when image lacks TERM also remains valid
    no_term_ctr = deepcopy(base_container)
    no_term_ctr["Config"]["Env"] = ["PATH=/usr/bin", "container=docker"]
    verify_podman_periphery_readback(
        no_term_ctr,
        image=image_without_term,
        expected_image=IMAGE,
        expected_image_id=IMAGE_ID,
        expected_cpu_millis=1000,
        expected_memory_bytes=536870912,
        expected_owner="owner-ref",
        expected_project="example-stack",
        expected_service="worker",
        expected_volumes={},
        podman_socket=PODMAN_SOCK,
        trusted_systemd=True,
    )

    # Non-xterm implicit TERM or unrelated extra env vars still fail closed
    for bad_env in (
        ["PATH=/usr/bin", "container=docker", "TERM=vt100"],
        ["PATH=/usr/bin", "container=docker", "TERM=xterm-256color"],
        ["PATH=/usr/bin", "container=docker", "TERM="],
        ["PATH=/usr/bin", "container=docker", "TERM=xterm", "INJECTED=1"],
    ):
        bad_ctr = deepcopy(base_container)
        bad_ctr["Config"]["Env"] = bad_env
        with pytest.raises(PlanError, match="image configuration changed"):
            verify_podman_periphery_readback(
                bad_ctr,
                image=image_without_term,
                expected_image=IMAGE,
                expected_image_id=IMAGE_ID,
                expected_cpu_millis=1000,
                expected_memory_bytes=536870912,
                expected_owner="owner-ref",
                expected_project="example-stack",
                expected_service="worker",
                expected_volumes={},
                podman_socket=PODMAN_SOCK,
                trusted_systemd=True,
            )

    # When the image explicitly declares TERM, observed TERM must match that declared value
    image_with_term = deepcopy(image_without_term)
    image_with_term["Config"]["Env"] = ["PATH=/usr/bin", "TERM=dumb"]
    with pytest.raises(PlanError, match="image configuration changed"):
        verify_podman_periphery_readback(
            base_container,
            image=image_with_term,
            expected_image=IMAGE,
            expected_image_id=IMAGE_ID,
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
            expected_owner="owner-ref",
            expected_project="example-stack",
            expected_service="worker",
            expected_volumes={},
            podman_socket=PODMAN_SOCK,
            trusted_systemd=True,
        )
    matching_term_ctr = deepcopy(base_container)
    matching_term_ctr["Config"]["Env"] = ["PATH=/usr/bin", "container=docker", "TERM=dumb"]
    verify_podman_periphery_readback(
        matching_term_ctr,
        image=image_with_term,
        expected_image=IMAGE,
        expected_image_id=IMAGE_ID,
        expected_cpu_millis=1000,
        expected_memory_bytes=536870912,
        expected_owner="owner-ref",
        expected_project="example-stack",
        expected_service="worker",
        expected_volumes={},
        podman_socket=PODMAN_SOCK,
        trusted_systemd=True,
    )

    # Non-TTY workloads (trusted_systemd=False) still reject undeclared TERM=xterm
    non_tty_ctr = deepcopy(base_container)
    non_tty_ctr["Config"]["Tty"] = False
    non_tty_ctr["Config"]["Env"] = ["PATH=/usr/bin", "TERM=xterm"]
    non_tty_ctr["HostConfig"]["CapAdd"] = []
    non_tty_ctr["HostConfig"]["Tmpfs"] = {}
    with pytest.raises(PlanError, match="image configuration changed"):
        verify_podman_periphery_readback(
            non_tty_ctr,
            image=image_without_term,
            expected_image=IMAGE,
            expected_image_id=IMAGE_ID,
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
            expected_owner="owner-ref",
            expected_project="example-stack",
            expected_service="worker",
            expected_volumes={},
            podman_socket=PODMAN_SOCK,
            trusted_systemd=False,
        )


def test_podman_trusted_systemd_readback_accepts_podman_5_4_safe_tmpfs_defaults() -> None:
    owner = "f" * 64
    home_mount = podman_volume("home-a")["Mountpoint"]
    work_mount = podman_volume("workspace-a")["Mountpoint"]
    image = {"Config": {"Env": ["PATH=/usr/bin"], "Cmd": ["/sbin/init"], "Entrypoint": [], "User": "1000:1000"}}

    def make_container(run_opts: str, lock_opts: str) -> dict[str, Any]:
        return {
            "Id": "d" * 64,
            "Image": RAW_IMAGE_HEX,
            "Config": {
                "Image": IMAGE,
                "User": "1000:1000",
                "Hostname": "d" * 12,
                "Env": ["PATH=/usr/bin", "container=docker"],
                "Cmd": ["/sbin/init"],
                "Entrypoint": [],
                "Tty": True,
                "Labels": {
                    "fleet-manager.owner": owner,
                    "com.docker.compose.project": "worker-stack",
                    "com.docker.compose.service": "worker",
                },
            },
            "State": {
                "Running": True,
                "Status": "running",
                "Paused": False,
                "Restarting": False,
                "Dead": False,
                "Pid": 123,
                "StartedAt": "2026-06-01T00:00:00Z",
            },
            "HostConfig": {
                "Privileged": False,
                "Memory": 536870912,
                "MemorySwap": 536870912,
                "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
                "NanoCpus": 0,
                "CpuQuota": 100000,
                "CpuPeriod": 100000,
                "CapAdd": ["CAP_SYS_ADMIN"],
                "PidMode": "private",
                "PortBindings": {},
                "Tmpfs": {
                    "/run": run_opts,
                    "/run/lock": lock_opts,
                },
                "NetworkMode": "bridge",
            },
            "NetworkSettings": {
                "Networks": {"worker-stack_default": {"NetworkID": "net-1"}},
            },
            "Mounts": [
                {
                    "Type": "volume",
                    "Name": "home-a",
                    "Destination": "/home/vscode",
                    "RW": True,
                    "Source": home_mount,
                },
                {
                    "Type": "volume",
                    "Name": "workspace-a",
                    "Destination": "/workspaces",
                    "RW": True,
                    "Source": work_mount,
                },
                {
                    "Type": "tmpfs",
                    "Destination": "/run",
                    "RW": True,
                    "Source": "tmpfs",
                },
                {
                    "Type": "tmpfs",
                    "Destination": "/run/lock",
                    "RW": True,
                    "Source": "tmpfs",
                },
            ],
        }

    expected_volumes = {
        "/home/vscode": ("home-a", home_mount, False),
        "/workspaces": ("workspace-a", work_mount, False),
    }

    # Representative Podman 5.4 implicit safe defaults: rprivate, nodev, tmpcopyup (with m or byte sizes)
    for run_opts, lock_opts in (
        (
            "rw,rprivate,nosuid,nodev,tmpcopyup,size=256m,exec",
            "rw,rprivate,nosuid,nodev,tmpcopyup,size=64m,exec",
        ),
        (
            "rw,rprivate,nosuid,nodev,tmpcopyup,size=268435456,exec",
            "rw,rprivate,nosuid,nodev,tmpcopyup,size=67108864,exec",
        ),
        (
            "rw,exec,nosuid,size=256m",
            "rw,exec,nosuid,size=64m",
        ),
    ):
        result = verify_podman_periphery_readback(
            make_container(run_opts, lock_opts),
            image=image,
            expected_image=IMAGE,
            expected_image_id=IMAGE_ID,
            expected_cpu_millis=1000,
            expected_memory_bytes=536870912,
            expected_owner=owner,
            expected_project="worker-stack",
            expected_service="worker",
            expected_volumes=expected_volumes,
            podman_socket=PODMAN_SOCK,
            trusted_systemd=True,
        )
        assert result["runtime_engine"] == "podman"

    # Unsafe, missing-security, or mismatched tmpfs options remain strictly rejected
    for bad_run_opts in (
        "rw,rprivate,suid,nodev,tmpcopyup,size=256m,exec",
        "rw,rprivate,nosuid,dev,tmpcopyup,size=256m,exec",
        "rw,rprivate,nosuid,nodev,tmpcopyup,size=256m,noexec",
        "rw,rshared,nosuid,nodev,tmpcopyup,size=256m,exec",
        "rw,shared,nosuid,nodev,tmpcopyup,size=256m,exec",
        "ro,rprivate,nosuid,nodev,tmpcopyup,size=256m,exec",
        "rw,rprivate,nodev,tmpcopyup,size=256m,exec",
        "rw,rprivate,nosuid,nodev,tmpcopyup,size=512m,exec",
        "rw,rprivate,nosuid,nodev,tmpcopyup,size=256m,size=268435456,exec",
    ):
        with pytest.raises(PlanError, match="volatile storage"):
            verify_podman_periphery_readback(
                make_container(bad_run_opts, "rw,rprivate,nosuid,nodev,tmpcopyup,size=64m,exec"),
                image=image,
                expected_image=IMAGE,
                expected_image_id=IMAGE_ID,
                expected_cpu_millis=1000,
                expected_memory_bytes=536870912,
                expected_owner=owner,
                expected_project="worker-stack",
                expected_service="worker",
                expected_volumes=expected_volumes,
                podman_socket=PODMAN_SOCK,
                trusted_systemd=True,
            )


def test_assert_container_unchanged_rejects_podman_bridge_network_drift() -> None:
    """Changing NetworkSettings.Networks between paired Podman inspections must fail closed."""
    from fleet_manager.komodo_workload_specs import assert_container_unchanged

    base: dict[str, Any] = {
        "Id": "e" * 64,
        "Image": RAW_IMAGE_HEX,
        "Config": {
            "Image": IMAGE,
            "User": "1000:1000",
            "Env": ["PATH=/usr/bin"],
            "Cmd": ["run"],
            "Entrypoint": [],
            "Labels": {"fleet-manager.owner": "owner-ref"},
        },
        "State": {
            "Running": True,
            "Status": "running",
            "Paused": False,
            "Restarting": False,
            "Dead": False,
            "Pid": 55,
            "StartedAt": "2026-06-01T00:00:00Z",
        },
        "HostConfig": {
            "Privileged": False,
            "Memory": 536870912,
            "MemorySwap": 536870912,
            "NetworkMode": "bridge",
        },
        "NetworkSettings": {
            "Networks": {"worker-stack_default": {"NetworkID": "net-1"}},
        },
        "Mounts": [],
    }
    same = deepcopy(base)
    assert_container_unchanged(base, same, fingerprint=native_fingerprint)

    # Switch to a foreign network (same NetworkMode="bridge" & identical native_fingerprint!)
    switched_name = deepcopy(base)
    switched_name["NetworkSettings"]["Networks"] = {"foreign_net": {"NetworkID": "net-2"}}
    assert native_fingerprint(switched_name) == native_fingerprint(base)
    with pytest.raises(PlanError, match="changed during readback"):
        assert_container_unchanged(base, switched_name, fingerprint=native_fingerprint)

    # Recreated network with different NetworkID also fails closed
    switched_id = deepcopy(base)
    switched_id["NetworkSettings"]["Networks"] = {"worker-stack_default": {"NetworkID": "net-999"}}
    with pytest.raises(PlanError, match="changed during readback"):
        assert_container_unchanged(base, switched_id, fingerprint=native_fingerprint)

