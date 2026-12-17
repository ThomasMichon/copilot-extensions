"""Explicit single-role Komodo 2.3.4 execution; ordinary planning stays inert."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import Enum
import re
import time
from typing import Any, cast
from urllib.parse import urlsplit

import aiohttp

from .komodo_evidence import native_fingerprint
from .komodo_roles import KomodoRoleProvider
from .komodo_workload_specs import (
    CONFIG_REVISION_LABEL,
    CompanionServiceSpec as CompanionServiceSpec,
    ConfigMountSpec as ConfigMountSpec,
    VolumeMountSpec as VolumeMountSpec,
    compose_volume_key,
    expected_volume_map,
    service_config_revision,
    validate_companion_dag,
    validate_service_mounts,
    validate_shared_config_mounts,
    verify_stack_service_container,
)
from .node_journal import NodeJournal
from .operations import OperationIntent, TargetReceipt
from .planning import PlanError, canonical, decode, digest, identifier, integer
from .podman_verifier import (
    normalize_image_digest,
    verify_podman_engine_observation,
    verify_podman_volume_identity,
    verify_rootless_podman_socket,
)
from .role_bindings import ProviderInstance, RoleBinding
from .runtime_admission import AdmissionAuthority, Permit

CONTRACT = "fleet-manager.komodo-workload.v1"
MAX_RESPONSE = 256 * 1024
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}\Z")
_IMAGE = re.compile(r"[a-z0-9][a-z0-9./:_-]*@sha256:[0-9a-f]{64}\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_CONFIG_REVISION = re.compile(r"[0-9a-f]{64}\Z")
_RUNTIME_ENGINES = frozenset({"docker", "podman"})


def _podman_volume_identity(value: object) -> dict[str, Any]:
    return verify_podman_volume_identity(value, require_rootless_storage=True)


def object_id(value: object) -> str:
    """Full Komodo resources use BSON JSON, unlike resource list items."""
    if not isinstance(value, dict):
        raise PlanError("Komodo original resource identity is unavailable")
    raw = value.get("_id")
    if (not isinstance(raw, dict) or set(raw) != {"$oid"}
            or type(raw.get("$oid")) is not str
            or not re.fullmatch(r"[0-9a-f]{24}", raw["$oid"])):
        raise PlanError("Komodo original resource identity is unavailable")
    return str(raw["$oid"])


def server_identity(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PlanError("Komodo selected Server identity is unavailable")
    config, info = value.get("config"), value.get("info")
    if (not isinstance(config, dict) or config.get("enabled") is not True
            or not isinstance(info, dict) or not info.get("public_key")
            or value.get("template") is not False):
        raise PlanError("Komodo selected Server identity is unavailable")
    return {"id": object_id(value), "name": value.get("name"),
            "config": config, "public_key": info["public_key"]}


def volume_identity(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PlanError("Komodo existing persistent volume identity is unavailable")
    if (value.get("Driver") != "local" or value.get("Scope") != "local"
            or value.get("Options") != {} or value.get("ClusterVolume") is not None
            or not value.get("CreatedAt") or not value.get("Mountpoint")):
        raise PlanError("Komodo existing persistent volume identity is unavailable")
    return {key: value.get(key) for key in
            ("Name", "Driver", "Scope", "Options", "CreatedAt", "Mountpoint", "Labels")}


@dataclass(frozen=True)
class KomodoWorkloadSelection:
    """Trusted producers authenticate these inputs; constructing them grants nothing."""

    instance: ProviderInstance
    binding: RoleBinding
    fleet: str
    installation: str
    generation: int
    policy_revision: str
    valid_until: int
    endpoint: str
    controller: str
    server: bytes
    home_volume: bytes
    workspace_volume: bytes
    image: str
    image_id: str
    cpu_millis: int
    memory_bytes: int
    custody_ref: str
    stack_id: str | None = None
    previous_config: bytes | None = None
    previous_container: str | None = None
    trusted_systemd: bool = False
    seconds: int = 30
    runtime_engine: str = "docker"
    podman_socket: str | None = None
    engine_observation: bytes | None = None
    extra_volumes: tuple[VolumeMountSpec, ...] = ()
    config_mounts: tuple[ConfigMountSpec, ...] = ()
    companion_services: tuple[CompanionServiceSpec, ...] = ()

    def __post_init__(self) -> None:
        if (type(self.instance) is not ProviderInstance or type(self.binding) is not RoleBinding
                or self.instance.implementation != "komodo"
                or self.binding.provider != self.instance.name
                or self.binding.implementation not in KomodoRoleProvider.contract.role_implementations
                or self.binding.depends_on):
            raise PlanError("Komodo workload requires one exact independently admitted role")
        if set(self.binding.requires) - set(KomodoRoleProvider.contract.capabilities):
            raise PlanError("Komodo workload has unsupported provider requirements")
        if self.runtime_engine not in _RUNTIME_ENGINES:
            raise PlanError("Komodo workload runtime_engine must be 'docker' or 'podman'")
        if self.runtime_engine == "podman":
            if self.podman_socket is None:
                raise PlanError("Komodo Podman workload requires explicit rootless podman_socket evidence")
            verify_rootless_podman_socket(self.podman_socket)
            if self.engine_observation is None:
                raise PlanError("Komodo Podman workload requires canonical engine_observation evidence")
        elif self.podman_socket is not None or self.engine_observation is not None:
            raise PlanError("Komodo Docker workload cannot supply Podman socket or engine observation")
        for value in (self.fleet, self.installation, self.policy_revision,
                      self.controller, self.custody_ref):
            identifier(value, "Komodo workload owner reference")
        for value in (self.binding.role, self.binding.resource):
            if not _NAME.fullmatch(value):
                raise PlanError("Komodo workload requires an exact Compose name")
        if self.runtime_engine == "podman":
            canonical_image_id = normalize_image_digest(self.image_id, label="Komodo workload image_id")
            if (_IMAGE.fullmatch(self.image) is None and _DIGEST.fullmatch(self.image) is None):
                raise PlanError("Komodo workload requires immutable image identities")
            if _DIGEST.fullmatch(self.image) and self.image != canonical_image_id:
                raise PlanError("Komodo workload requires immutable image identities")
        elif ((_IMAGE.fullmatch(self.image) is None and _DIGEST.fullmatch(self.image) is None)
                or _DIGEST.fullmatch(self.image_id) is None
                or _DIGEST.fullmatch(self.image) and self.image != self.image_id):
            raise PlanError("Komodo workload requires immutable image identities")
        integer(self.generation, "workload generation", minimum=1)
        integer(self.valid_until, "workload expiry", minimum=1)
        integer(self.seconds, "workload deadline", minimum=1, maximum=90)
        integer(self.cpu_millis, "workload CPU", minimum=100, maximum=64000)
        integer(self.memory_bytes, "workload memory", minimum=134217728, maximum=137438953472)
        if type(self.trusted_systemd) is not bool:
            raise PlanError("Komodo workload profile must be explicit")
        endpoint = urlsplit(self.endpoint)
        if (endpoint.scheme not in ("http", "https") or not endpoint.hostname
                or endpoint.username or endpoint.password or endpoint.query or endpoint.fragment
                or endpoint.path not in ("", "/")
                or (endpoint.scheme == "http" and endpoint.hostname not in ("127.0.0.1", "::1"))):
            raise PlanError("Komodo requires selected TLS or authenticated loopback publication")
        server = self._record(self.server)
        srv_ident = server_identity(server)
        if self.runtime_engine == "podman":
            assert self.podman_socket is not None
            verify_podman_engine_observation(
                self.engine_observation,
                expected_socket=self.podman_socket,
                expected_server_public_key=str(srv_ident["public_key"]),
            )
        vol_check = _podman_volume_identity if self.runtime_engine == "podman" else volume_identity
        volumes = [vol_check(self._record(raw)) for raw in
                   (self.home_volume, self.workspace_volume)]
        if (volumes[0]["Name"] == volumes[1]["Name"]
                or any(not _NAME.fullmatch(item["Name"]) for item in volumes)):
            raise PlanError("Komodo workload persistent volumes must be distinct exact names")
        reserved_targets: tuple[str, ...] = ("/home/vscode", "/workspaces")
        if self.trusted_systemd:
            reserved_targets = (*reserved_targets, "/run", "/run/lock")
        validate_service_mounts(reserved_targets, self.extra_volumes, self.config_mounts)
        base_volume_names = {volumes[0]["Name"], volumes[1]["Name"]}
        seen_records: dict[str, bytes] = {
            volumes[0]["Name"]: self.home_volume,
            volumes[1]["Name"]: self.workspace_volume,
        }
        for vol in self.extra_volumes:
            if vol.name in base_volume_names:
                raise PlanError("Komodo workload extra volume names must be distinct from base volumes")
            vol_check(self._record(vol.volume_record))
            seen_records[vol.name] = vol.volume_record
        validate_companion_dag(self.binding.role, self.companion_services)
        validate_shared_config_mounts({
            self.binding.role: self.config_mounts,
            **{comp.name: comp.config_mounts for comp in self.companion_services},
        })
        for comp in self.companion_services:
            for vol in comp.volumes:
                vol_check(self._record(vol.volume_record))
                prior_record = seen_records.get(vol.name)
                if prior_record is not None and prior_record != vol.volume_record:
                    raise PlanError("Komodo workload shared volume records disagree")
                seen_records[vol.name] = vol.volume_record
        if self.stack_id is None:
            if self.previous_config is not None or self.previous_container is not None:
                raise PlanError("Komodo new Stack cannot claim incumbent custody")
        else:
            object_id({"_id": {"$oid": self.stack_id}})
            if self.previous_config is None or self.previous_container is None:
                raise PlanError("Komodo incumbent requires independently authenticated custody")
            previous = self._record(self.previous_config)
            file_contents = previous.get("file_contents")
            if not isinstance(file_contents, str):
                raise PlanError("Komodo incumbent configuration or storage differs from selection")
            compose_obj = decode(file_contents.encode())
            if not isinstance(compose_obj, dict):
                raise PlanError("Komodo incumbent configuration or storage differs from selection")
            expected = self.compose()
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
            if (compose_obj != expected or previous != self.config(contents=file_contents)
                    or not re.fullmatch(r"mounts-v2:[0-9a-f]{64}", self.previous_container)):
                raise PlanError("Komodo incumbent configuration or storage differs from selection")

    @staticmethod
    def _record(raw: bytes) -> dict[str, Any]:
        if type(raw) is not bytes:
            raise PlanError("Komodo selection requires immutable canonical owner records")
        value = decode(raw)
        if not isinstance(value, dict) or canonical(value) != raw:
            raise PlanError("Komodo selection requires canonical owner records")
        return value

    @property
    def resource(self) -> str:
        return digest({"controller": self.controller, "server": object_id(self._record(self.server)),
                       "project": self.binding.resource})

    def compose(self) -> dict[str, Any]:
        home, workspace = (str(self._record(raw)["Name"]) for raw in
                           (self.home_volume, self.workspace_volume))
        top_volumes: dict[str, dict[str, Any]] = {
            "home": {"external": True, "name": home},
            "workspace": {"external": True, "name": workspace},
        }
        name_to_key: dict[str, str] = {home: "home", workspace: "workspace"}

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
            *(register_volume(vol) for vol in self.extra_volumes),
            *(cm.compose_entry() for cm in self.config_mounts),
        ]
        primary_labels: dict[str, str] = {"fleet-manager.owner": self.resource}
        primary_config_revision = service_config_revision(self.config_mounts)
        if primary_config_revision is not None:
            primary_labels[CONFIG_REVISION_LABEL] = primary_config_revision
        service: dict[str, Any] = {
            "image": self.image, "pull_policy": "never", "restart": "unless-stopped",
            "cpus": self.cpu_millis / 1000, "mem_limit": self.memory_bytes,
            "memswap_limit": self.memory_bytes,
            "volumes": primary_volumes,
            "labels": primary_labels,
        }
        if self.trusted_systemd:
            service.update(cap_add=["SYS_ADMIN"], tty=True,
                           environment={"container": "docker"},
                           tmpfs=["/run:rw,exec,nosuid,size=256m",
                                  "/run/lock:rw,exec,nosuid,size=64m"])
        services: dict[str, dict[str, Any]] = {self.binding.role: service}
        for comp in self.companion_services:
            comp_labels: dict[str, str] = {"fleet-manager.owner": self.resource}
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

    def config(self, *, contents: str | None = None) -> dict[str, Any]:
        config: dict[str, Any] = dict.fromkeys((
            "swarm_id", "linked_repo", "repo", "commit", "clone_path", "git_account",
            "webhook_secret", "run_directory", "registry_provider", "registry_account",
            "compose_cmd_wrapper", "environment",
        ), "")
        config.update(dict.fromkeys((
            "run_build", "poll_for_updates", "auto_update", "auto_update_all_services",
            "destroy_before_deploy", "reclone", "webhook_enabled", "webhook_force_deploy",
            "files_on_host", "auto_pull",
        ), False))
        for key in ("links", "auto_update_skip_services", "file_paths", "additional_env_files",
                    "config_files", "extra_args", "build_extra_args",
                    "compose_cmd_wrapper_include", "ignore_services"):
            config[key] = []
        config.update(
            server_id=object_id(self._record(self.server)), project_name=self.binding.resource,
            git_provider="github.com", git_https=True, branch="main",
            env_file_path=".env", send_alerts=True, skip_secret_interp=True,
            pre_deploy={"path": "", "command": "", "shell_mode": False},
            post_deploy={"path": "", "command": "", "shell_mode": False},
            file_contents=canonical(self.compose()).decode() + "\n" if contents is None else contents,
        )
        return config

    @property
    def deployment_digest(self) -> str:
        vol_check = _podman_volume_identity if self.runtime_engine == "podman" else volume_identity
        payload: dict[str, Any] = {
            "contract": CONTRACT, "instance": self.instance.as_dict(),
            "binding": self.binding.as_dict(), "fleet": self.fleet,
            "installation": self.installation, "generation": self.generation,
            "policy_revision": self.policy_revision,
            "endpoint": self.endpoint, "controller": self.controller,
            "server": server_identity(self._record(self.server)), "custody": self.custody_ref,
            "volumes": [vol_check(self._record(raw)) for raw in
                        (self.home_volume, self.workspace_volume)],
            "config": self.config(), "image_id": self.image_id, "stack_id": self.stack_id,
            "previous_config": None if self.previous_config is None else decode(self.previous_config),
            "previous_container": self.previous_container, "seconds": self.seconds,
        }
        if (self.runtime_engine != "docker" or self.extra_volumes
                or self.config_mounts or self.companion_services):
            extra_identities: list[dict[str, Any]] = []
            seen_extra: set[str] = set()
            for vol in (*self.extra_volumes, *(v for c in self.companion_services for v in c.volumes)):
                if vol.name not in seen_extra:
                    extra_identities.append(vol_check(self._record(vol.volume_record)))
                    seen_extra.add(vol.name)
            payload.update(
                runtime_engine=self.runtime_engine,
                podman_socket=self.podman_socket,
                engine_observation_sha256=(
                    None if self.engine_observation is None else digest(decode(self.engine_observation))
                ),
                extra_volumes=[vol.as_dict() for vol in self.extra_volumes],
                extra_volume_identities=extra_identities,
                config_mounts=[cm.as_dict() for cm in self.config_mounts],
                companion_services=[comp.as_dict() for comp in self.companion_services],
            )
        return digest(payload)


@dataclass(frozen=True)
class KomodoProjectCensus:
    """Existing physical owner authenticates a current native census, not Core cache."""

    server_fingerprint: str
    projects: tuple[str, ...]
    observed_at: int
    valid_until: int

    def __post_init__(self) -> None:
        if (type(self.server_fingerprint) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", self.server_fingerprint)
                or type(self.projects) is not tuple or len(self.projects) > 256
                or len(set(self.projects)) != len(self.projects)):
            raise PlanError("Komodo current native project census is unavailable")
        for name in self.projects:
            identifier(name, "Komodo native project")
        integer(self.observed_at, "Komodo project observation time")
        integer(self.valid_until, "Komodo project observation expiry")
        if not self.observed_at < self.valid_until <= self.observed_at + 5:
            raise PlanError("Komodo current native project census must have a finite freshness bound")


class KomodoWorkloadOwner:
    """Code-selected caller-owned work, never an automatic planner or API proxy."""

    def __init__(self, *, current: Callable[[], KomodoWorkloadSelection],
                 credentials: Callable[[], tuple[str, str] | str],
                 custody: Callable[[KomodoWorkloadSelection], AbstractContextManager[Callable[[], Any]]],
                 journal: NodeJournal, admission: AdmissionAuthority,
                 authority: str, clock: Callable[[], int],
                 current_projects: Callable[[KomodoWorkloadSelection], KomodoProjectCensus] | None = None) -> None:
        if not all(map(callable, (current, credentials, custody, clock))):
            raise PlanError("Komodo workload requires existing code-registered owners")
        if current_projects is not None and not callable(current_projects):
            raise PlanError("Komodo native census requires its existing code-registered owner")
        self.current, self.credentials, self.custody = current, credentials, custody
        self.journal, self.admission, self.authority, self.clock = journal, admission, authority, clock
        self.current_projects = current_projects

    def _selected(self, request: OperationIntent, expected: str | None = None) -> KomodoWorkloadSelection:
        selected = self.current()
        if type(selected) is not KomodoWorkloadSelection:
            raise PlanError("Komodo workload selection is unavailable")
        value: dict[str, Any] = cast(Any, request).to_dict()
        content = selected.deployment_digest
        if (self.clock() >= selected.valid_until or value["command"] != "manager.converge"
                or value["authority"] != self.authority or value["target"] != selected.binding.target
                or value["generation"] != selected.generation
                or value["parameters"] != {"deployment": content}
                or expected is not None and content != expected
                or (self.journal.authority, self.journal.installation, self.journal.target)
                != (self.authority, selected.installation, selected.binding.target)):
            raise PlanError("Komodo workload operation differs from current selected owner")
        return selected

    def converge(self, request: OperationIntent, permit: Permit) -> TargetReceipt:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise PlanError("Komodo workload requires a caller-owned synchronous worker")
        permits = [permit]
        try:
            return asyncio.run(self._converge(request, permits))
        finally:
            self.admission.discard(permits[0])

    async def _converge(self, request: OperationIntent, permits: list[Permit]) -> TargetReceipt:
        journal = cast(Any, self.journal)
        req_any = cast(Any, request)
        receipt_cls = cast(Any, TargetReceipt)
        permit = permits[0]
        selected = self._selected(request)
        content = selected.deployment_digest
        deadline = time.monotonic() + selected.seconds
        with self.custody(selected) as custody_check:
            if not callable(custody_check):
                raise PlanError("Komodo workload requires an active exact-resource custody checkpoint")

            def checkpoint() -> None:
                nonlocal permit
                self._selected(request, content)
                if custody_check() is not None:
                    raise PlanError("Komodo workload custody checkpoint returned unsupported evidence")
                permit = self.admission.revalidate(permit, request)
                permits[0] = permit
                if permit.fleet != selected.fleet:
                    raise PlanError("Komodo workload permit fleet differs from selection")
                if time.monotonic() >= deadline:
                    raise PlanError("Komodo workload response deadline expired")

            def project_absent() -> None:
                checkpoint()
                if self.current_projects is None:
                    raise PlanError("Komodo creation requires current authenticated native project absence")
                census = self.current_projects(selected)
                now = self.clock()
                if (type(census) is not KomodoProjectCensus
                        or census.server_fingerprint != digest(server_identity(selected._record(selected.server)))
                        or not census.observed_at <= now < census.valid_until
                        or selected.binding.resource in census.projects):
                    raise PlanError("Komodo current authenticated project absence is unproved")
                checkpoint()

            async with aiohttp.ClientSession(
                trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                connector=aiohttp.TCPConnector(limit=1),
            ) as client:
                async def call(path: str, payload: dict[str, Any]) -> Any:
                    checkpoint()
                    supplied = self.credentials()
                    if type(supplied) is str:
                        headers = {"authorization": supplied}
                    elif type(supplied) is tuple and len(supplied) == 2:
                        headers = {"x-api-key": supplied[0], "x-api-secret": supplied[1]}
                    else:
                        raise PlanError("Komodo existing API credentials are unavailable")
                    if any(type(value) is not str or not 0 < len(value) <= 8192
                           or any(ord(char) < 33 or ord(char) > 126 for char in value)
                           for value in headers.values()):
                        raise PlanError("Komodo existing API credentials are unavailable")
                    try:
                        async with client.post(
                            selected.endpoint.rstrip("/") + path, json=payload, headers=headers,
                            allow_redirects=False, timeout=aiohttp.ClientTimeout(
                                total=min(5, max(0.001, deadline - time.monotonic()))),
                        ) as response:
                            if response.status != 200:
                                raise PlanError("Komodo selected API request was refused")
                            data = bytearray()
                            async for chunk in response.content.iter_chunked(8192):
                                data.extend(chunk)
                                if len(data) > MAX_RESPONSE:
                                    raise PlanError("Komodo workload response exceeds byte bound")
                            result = decode(bytes(data))
                            expected_type: type[Any] = list if path in (
                                "/read/ListStacks", "/read/ListComposeProjects", "/read/ListStackServices",
                            ) else dict
                            if type(result) is not expected_type:
                                raise PlanError("Komodo workload response has an unsupported shape")
                    except (aiohttp.ClientError, asyncio.TimeoutError):
                        raise PlanError("Komodo workload response is unavailable or uncertain") from None
                    finally:
                        del supplied, headers
                    checkpoint()
                    return result

                async def prerequisites() -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
                    if await call("/read/GetVersion", {}) != {"version": "2.3.4"}:
                        raise PlanError("Komodo workload requires the qualified 2.3.4 API")
                    server: dict[str, Any] = await call("/read/GetServer", {"server": server_id})
                    if server_identity(server) != server_identity(selected._record(selected.server)):
                        raise PlanError("Komodo selected physical Server changed")
                    periphery: dict[str, Any] = await call(
                        "/read/GetPeripheryInformation", {"server": server_id}
                    )
                    if (periphery.get("version") != "2.3.4"
                            or periphery.get("docker_connected") is not True
                            or periphery.get("public_key") != server["info"]["public_key"]):
                        raise PlanError("Komodo current Periphery identity differs from selection")
                    if selected.runtime_engine == "podman":
                        assert selected.podman_socket is not None
                        verify_podman_engine_observation(
                            selected.engine_observation,
                            expected_socket=selected.podman_socket,
                            expected_server_public_key=str(periphery["public_key"]),
                        )
                    vol_check = (
                        _podman_volume_identity
                        if selected.runtime_engine == "podman"
                        else volume_identity
                    )
                    volume_records: list[bytes] = [selected.home_volume, selected.workspace_volume]
                    seen_vol_names = {
                        str(selected._record(selected.home_volume)["Name"]),
                        str(selected._record(selected.workspace_volume)["Name"]),
                    }
                    for vol in (*selected.extra_volumes,
                                *(v for c in selected.companion_services for v in c.volumes)):
                        if vol.name not in seen_vol_names:
                            volume_records.append(vol.volume_record)
                            seen_vol_names.add(vol.name)
                    for raw in volume_records:
                        volume = selected._record(raw)
                        actual = await call("/read/InspectVolume",
                                            {"server": server_id, "volume": volume["Name"]})
                        if vol_check(actual) != vol_check(volume):
                            raise PlanError("Komodo original persistent volume changed")

                    async def check_image(img_ref: str, img_id: str) -> dict[str, Any]:
                        inspected = cast(
                            dict[str, Any],
                            await call("/read/InspectImage", {"server": server_id, "image": img_ref}),
                        )
                        if selected.runtime_engine == "podman":
                            expected_id = normalize_image_digest(img_id)
                            observed_id = normalize_image_digest(inspected.get("Id"))
                            if (observed_id != expected_id
                                    or img_ref != expected_id
                                    and img_ref not in inspected.get("RepoDigests", [])):
                                raise PlanError("Komodo selected image is unavailable on the exact Server")
                        elif (inspected.get("Id") != img_id
                                or img_ref != img_id
                                and img_ref not in inspected.get("RepoDigests", [])):
                            raise PlanError("Komodo selected image is unavailable on the exact Server")
                        return inspected

                    images: dict[str, dict[str, Any]] = {
                        selected.binding.role: await check_image(selected.image, selected.image_id),
                    }
                    for comp in selected.companion_services:
                        images[comp.name] = await check_image(comp.image, comp.image_id)
                    return images, periphery

                async def inspect_incumbent_image(img_ref: str) -> tuple[dict[str, Any], str]:
                    inspected = cast(
                        dict[str, Any],
                        await call("/read/InspectImage", {"server": server_id, "image": img_ref}),
                    )
                    repo_digests = inspected.get("RepoDigests")
                    digest_list = repo_digests if isinstance(repo_digests, list) else []
                    if selected.runtime_engine == "podman":
                        observed_id = normalize_image_digest(inspected.get("Id"))
                        if img_ref != observed_id and img_ref not in digest_list:
                            raise PlanError("Komodo incumbent companion image is unavailable on the exact Server")
                        return inspected, observed_id
                    observed_id_raw = inspected.get("Id")
                    if (type(observed_id_raw) is not str
                            or _DIGEST.fullmatch(observed_id_raw) is None
                            or img_ref != observed_id_raw and img_ref not in digest_list):
                        raise PlanError("Komodo incumbent companion image is unavailable on the exact Server")
                    return inspected, observed_id_raw

                async def stack_read(stack_id: str) -> dict[str, Any]:
                    stack = cast(dict[str, Any], await call("/read/GetStack", {"stack": stack_id}))
                    if (object_id(stack) != stack_id or stack.get("name") != selected.binding.resource
                            or stack.get("template") is not False
                            or stack.get("config", {}).get("server_id") != server_id
                            or stack["config"].get("swarm_id") != ""
                            or stack["config"].get("project_name") != selected.binding.resource
                            or (stack.get("info") or {}).get("deployed_project_name")
                            not in (None, selected.binding.resource)):
                        raise PlanError("Komodo exact Stack or target custody changed")
                    actions = await call("/read/GetStackActionState", {"stack": stack_id})
                    if (not isinstance(actions, dict) or set(actions) != {
                        "pulling", "deploying", "starting", "restarting", "pausing",
                        "unpausing", "stopping", "destroying",
                    } or any(value is not False for value in actions.values())):
                        raise PlanError("Komodo original Stack still has unfinished backend work")
                    return stack

                async def readback(
                    stack_id: str, *, expected_native: str | None = None,
                ) -> dict[str, Any]:
                    stack = await stack_read(stack_id)
                    if stack["config"] != selected.config():
                        raise PlanError("Komodo Stack configuration differs from admitted content")
                    services = await call("/read/ListStackServices", {"stack": stack_id})
                    expected_services = {
                        selected.binding.role,
                        *(comp.name for comp in selected.companion_services),
                    }
                    if (not isinstance(services, list) or len(services) != len(expected_services)
                            or any(item.get("stack_id") != stack_id for item in services)
                            or {item.get("service") for item in services} != expected_services):
                        raise PlanError("Komodo Stack service set differs from admitted workload")
                    container = cast(
                        dict[str, Any],
                        await call("/read/InspectStackContainer",
                                   {"stack": stack_id, "service": selected.binding.role}),
                    )
                    if expected_native is not None and native_fingerprint(container) != expected_native:
                        raise PlanError("Komodo original no-deploy container was replaced or changed")
                    companion_containers: dict[str, dict[str, Any]] = {
                        comp.name: cast(
                            dict[str, Any],
                            await call("/read/InspectStackContainer",
                                       {"stack": stack_id, "service": comp.name}),
                        )
                        for comp in selected.companion_services
                    }
                    images, periphery = await prerequisites()
                    _verify_container(
                        container, selected, image=images[selected.binding.role],
                        periphery=periphery,
                    )
                    for comp in selected.companion_services:
                        _verify_companion_container(
                            companion_containers[comp.name], selected, comp,
                            image=images[comp.name], periphery=periphery,
                        )
                    if (await stack_read(stack_id))["config"] != selected.config():
                        raise PlanError("Komodo Stack changed during current readback")
                    after = cast(
                        dict[str, Any],
                        await call("/read/InspectStackContainer",
                                   {"stack": stack_id, "service": selected.binding.role}),
                    )
                    if (native_fingerprint(after) != native_fingerprint(container)
                            or any(after.get("State", {}).get(key) != container["State"].get(key)
                                   for key in ("Running", "Status", "Paused", "Restarting",
                                               "Dead", "Pid", "StartedAt"))):
                        raise PlanError("Komodo current container changed during readback")
                    for comp in selected.companion_services:
                        comp_after = cast(
                            dict[str, Any],
                            await call("/read/InspectStackContainer",
                                       {"stack": stack_id, "service": comp.name}),
                        )
                        comp_before = companion_containers[comp.name]
                        if (native_fingerprint(comp_after) != native_fingerprint(comp_before)
                                or any(comp_after.get("State", {}).get(key) != comp_before["State"].get(key)
                                       for key in ("Running", "Status", "Paused", "Restarting",
                                                   "Dead", "Pid", "StartedAt"))):
                            raise PlanError("Komodo current container changed during readback")
                    return {"deployment": content, "stack": stack_id, "container": container["Id"],
                            "config": digest(stack["config"]), "image": selected.image_id}

                server_id = object_id(selected._record(selected.server))
                checkpoint()
                held = journal.inspect_named_external(resource=selected.resource)
                if (held is not None and held.to_dict()["request_digest"] != request.request_digest
                        and held.to_dict()["status"] in ("accepted", "unknown")):
                    raise PlanError("Komodo physical workload has an unsettled original operation")
                images, periphery = await prerequisites()
                prior = journal.inspect(request)
                needs_deploy = True
                if prior is None or prior.to_dict()["status"] == "accepted":
                    if selected.stack_id is None:
                        project_absent()
                        stacks = await call("/read/ListStacks", {
                            "query": {"names": [selected.binding.resource]}, "page": 0, "limit": 2})
                        if stacks != []:
                            raise PlanError("Komodo matching names do not establish Stack or project custody")
                    else:
                        stack = await stack_read(selected.stack_id)
                        if (selected.previous_config is None
                                or stack["config"] != decode(selected.previous_config)):
                            raise PlanError("Komodo independently admitted incumbent configuration changed")
                        before = cast(
                            dict[str, Any],
                            await call("/read/InspectStackContainer", {
                                "stack": selected.stack_id, "service": selected.binding.role}),
                        )
                        if native_fingerprint(before) != selected.previous_container:
                            raise PlanError("Komodo independently admitted incumbent container changed")
                        if stack["config"] == selected.config():
                            _verify_container(
                                before, selected, image=images[selected.binding.role],
                                periphery=periphery, ready=False,
                            )
                            needs_deploy = before["State"]["Running"] is not True
                        if selected.companion_services or stack["config"] != selected.config():
                            services = await call("/read/ListStackServices", {"stack": selected.stack_id})
                            expected_services = {
                                selected.binding.role,
                                *(comp.name for comp in selected.companion_services),
                            }
                            if (not isinstance(services, list)
                                    or any(not isinstance(item, dict)
                                           or item.get("stack_id") != selected.stack_id
                                           for item in services)):
                                raise PlanError("Komodo Stack service set differs from admitted workload")
                            observed_list = [item.get("service") for item in services]
                            observed_services = set(observed_list)
                            if (len(observed_list) != len(observed_services)
                                    or not observed_services <= expected_services):
                                raise PlanError("Komodo Stack service set differs from admitted workload")
                            if selected.companion_services:
                                prev_compose = decode(stack["config"]["file_contents"].encode())
                                prev_services = (
                                    prev_compose.get("services")
                                    if isinstance(prev_compose, dict)
                                    else None
                                )
                                if not isinstance(prev_services, dict):
                                    raise PlanError("Komodo incumbent configuration is unavailable")
                                for comp in selected.companion_services:
                                    if comp.name not in observed_services:
                                        needs_deploy = True
                                        continue
                                    prev_svc = prev_services.get(comp.name)
                                    if not isinstance(prev_svc, dict):
                                        raise PlanError("Komodo incumbent companion configuration is unavailable")
                                    prev_image = prev_svc.get("image")
                                    prev_labels = prev_svc.get("labels")
                                    if not isinstance(prev_image, str) or not isinstance(prev_labels, dict):
                                        raise PlanError("Komodo incumbent companion configuration is unavailable")
                                    prev_config_revision = prev_labels.get(CONFIG_REVISION_LABEL)
                                    if (prev_config_revision is not None
                                            and type(prev_config_revision) is not str):
                                        raise PlanError("Komodo incumbent companion config revision is invalid")
                                    comp_before = cast(
                                        dict[str, Any],
                                        await call("/read/InspectStackContainer", {
                                            "stack": selected.stack_id, "service": comp.name}),
                                    )
                                    if prev_image == comp.image:
                                        comp_image = images[comp.name]
                                        comp_image_id = comp.image_id
                                    else:
                                        comp_image, comp_image_id = await inspect_incumbent_image(prev_image)
                                    _verify_companion_container(
                                        comp_before,
                                        selected,
                                        comp,
                                        image=comp_image,
                                        expected_image=prev_image,
                                        expected_image_id=comp_image_id,
                                        expected_config_revision=prev_config_revision,
                                        periphery=periphery,
                                        ready=False,
                                    )
                                    if comp_before["State"].get("Running") is not True:
                                        needs_deploy = True
                    checkpoint()
                receipt = cast(
                    TargetReceipt,
                    journal.accept_named_external(request, resource=selected.resource),
                )
                facts: dict[str, Any] = journal.external_evidence(request)
                status = cast(Any, receipt).to_dict()["status"]
                if status in ("succeeded", "failed"):
                    outcome = facts.get("outcome")
                    if outcome is None or digest(outcome) != cast(Any, receipt).to_dict()["result_ref"]:
                        raise PlanError("Komodo original terminal evidence is unavailable")
                    if status == "succeeded" and await readback(outcome["stack"]) != outcome:
                        raise PlanError("Komodo current workload differs from its original outcome")
                    checkpoint()
                    return receipt
                if status == "accepted":
                    journal.retain_external_evidence(
                        request, name="selection", evidence={"deployment": content})
                    journal.retain_external_evidence(
                        request, name="decision", evidence={
                            "mode": "mutation" if needs_deploy else "read-only",
                            "stack": selected.stack_id})
                    if not journal.begin_external(request):
                        raise PlanError("Komodo original workload attempt already began")
                    stack_id = selected.stack_id
                    if stack_id is None:
                        project_absent()
                        created = cast(
                            dict[str, Any],
                            await call("/write/CreateStack", {
                                "name": selected.binding.resource, "config": selected.config()}),
                        )
                        stack_id = object_id(created)
                        if (created.get("name") != selected.binding.resource
                                or created.get("template") is not False
                                or created.get("config") != selected.config()):
                            raise PlanError("Komodo Stack creation response differs from selected content")
                    elif selected.previous_config is not None and decode(selected.previous_config) != selected.config():
                        updated = cast(
                            dict[str, Any],
                            await call("/write/UpdateStack",
                                       {"id": stack_id, "config": selected.config()}),
                        )
                        if (object_id(updated) != stack_id
                                or updated.get("name") != selected.binding.resource
                                or updated.get("template") is not False
                                or updated.get("config") != selected.config()):
                            raise PlanError("Komodo Stack update response differs from selected content")
                    journal.retain_external_evidence(request, name="stack", evidence={"id": stack_id})
                    if (await stack_read(stack_id))["config"] != selected.config():
                        raise PlanError("Komodo write did not retain the exact selected configuration")
                    if needs_deploy:
                        await prerequisites()
                        if selected.stack_id is None:
                            project_absent()
                        deployment = cast(
                            dict[str, Any],
                            await call("/execute/DeployStack", {
                                "stack": stack_id, "services": [], "stop_time": None}),
                        )
                        _verify_update(deployment, stack_id)
                        journal.retain_external_evidence(
                            request, name="deployment", evidence={"id": object_id(deployment), "stack": stack_id})
                    else:
                        outcome = await readback(stack_id, expected_native=selected.previous_container)
                        journal.retain_external_evidence(request, name="outcome", evidence=outcome)
                    facts = journal.external_evidence(request)
                if facts.get("selection") != {"deployment": content}:
                    raise PlanError("Komodo original workload selection evidence changed")
                if "outcome" not in facts:
                    deployment_fact = facts.get("deployment")
                    if deployment_fact is None:
                        if facts.get("decision") != {"mode": "read-only", "stack": selected.stack_id}:
                            return cast(TargetReceipt, journal.inspect(request))
                        if selected.stack_id is None:
                            raise PlanError("Komodo read-only recovery requires incumbent stack identity")
                        outcome = await readback(
                            selected.stack_id, expected_native=selected.previous_container)
                        journal.retain_external_evidence(request, name="outcome", evidence=outcome)
                        facts = journal.external_evidence(request)
                if "outcome" not in facts:
                    deployment_fact = facts["deployment"]
                    stack_id = deployment_fact["stack"]
                    while True:
                        update = cast(
                            dict[str, Any],
                            await call("/read/GetUpdate", {"id": deployment_fact["id"]}),
                        )
                        _verify_update(update, stack_id)
                        if object_id(update) != deployment_fact["id"]:
                            raise PlanError("Komodo original deployment update identity changed")
                        if update["status"] == "Complete":
                            break
                        await asyncio.sleep(min(0.25, max(0, deadline - time.monotonic())))
                    if update.get("success") is not True:
                        # A completed failed action is evidence of failure, not convergence.
                        await stack_read(stack_id)
                        await prerequisites()
                        outcome = {"deployment": content, "stack": stack_id,
                                   "failed_update": deployment_fact["id"]}
                        terminal = "failed"
                    else:
                        outcome = await readback(stack_id)
                        terminal = "succeeded"
                    journal.retain_external_evidence(request, name="outcome", evidence=outcome)
                else:
                    outcome = facts["outcome"]
                    terminal = "failed" if "failed_update" in outcome else "succeeded"
                    if terminal == "succeeded" and await readback(outcome["stack"]) != outcome:
                        raise PlanError("Komodo retained outcome lacks current authenticated readback")
                    if terminal == "failed":
                        update = cast(
                            dict[str, Any],
                            await call("/read/GetUpdate", {"id": outcome["failed_update"]}),
                        )
                        _verify_update(update, outcome["stack"])
                        if (object_id(update) != outcome["failed_update"]
                                or update["status"] != "Complete" or update["success"] is not False
                                or (await stack_read(outcome["stack"]))["config"] != selected.config()):
                            raise PlanError("Komodo original failed outcome remains unconfirmed")
                checkpoint()
                value = req_any.to_dict()
                del value["parameters"]
                value.update(schema="fleet-manager.target-receipt", status=terminal,
                             sequence=journal.inspect(request).to_dict()["sequence"] + 1,
                             request_digest=request.request_digest, result_ref=digest(outcome))
                return cast(
                    TargetReceipt,
                    journal.reconcile(request, receipt_cls.from_dict(value), checkpoint=checkpoint),
                )


def _verify_update(value: dict[str, Any], stack: str) -> None:
    object_id(value)
    if (value.get("operation") != "DeployStack"
            or value.get("target") != {"type": "Stack", "id": stack}
            or value.get("status") not in ("Queued", "InProgress", "Complete")
            or type(value.get("success")) is not bool
            or value.get("status") == "Complete" and (
                type(value.get("end_ts")) not in (int, str)
                or not str(value["end_ts"]).isdigit())):
        raise PlanError("Komodo deployment response is not the original Stack operation")


class _Unset(Enum):
    TOKEN = 0


_UNSET = _Unset.TOKEN


def _verify_companion_container(
    value: dict[str, Any],
    selected: KomodoWorkloadSelection,
    companion: CompanionServiceSpec,
    *,
    image: dict[str, Any],
    periphery: dict[str, Any] | None = None,
    ready: bool = True,
    expected_image: str | None = None,
    expected_image_id: str | None = None,
    expected_config_revision: str | None | _Unset = _UNSET,
) -> None:
    resolved_config_revision: str | None = (
        service_config_revision(companion.config_mounts)
        if isinstance(expected_config_revision, _Unset)
        else expected_config_revision
    )
    verify_stack_service_container(
        value,
        runtime_engine=selected.runtime_engine,
        podman_socket=selected.podman_socket,
        service=companion.name,
        image=image,
        expected_image=companion.image if expected_image is None else expected_image,
        expected_image_id=companion.image_id if expected_image_id is None else expected_image_id,
        expected_cpu_millis=companion.cpu_millis,
        expected_memory_bytes=companion.memory_bytes,
        expected_owner=selected.resource,
        expected_project=selected.binding.resource,
        expected_volumes=expected_volume_map((), companion.volumes),
        expected_config_mounts={
            cm.target_path: (cm.source_path, cm.selinux_mode) for cm in companion.config_mounts
        },
        expected_config_revision=resolved_config_revision,
        expected_extra_env=dict(companion.environment) if companion.environment else None,
        periphery=periphery,
        trusted_systemd=False,
        ready=ready,
    )


def _verify_container(
    value: dict[str, Any],
    selected: KomodoWorkloadSelection,
    *,
    image: dict[str, Any],
    periphery: dict[str, Any] | None = None,
    ready: bool = True,
) -> None:
    verify_stack_service_container(
        value,
        runtime_engine=selected.runtime_engine,
        podman_socket=selected.podman_socket,
        service=selected.binding.role,
        image=image,
        expected_image=selected.image,
        expected_image_id=selected.image_id,
        expected_cpu_millis=selected.cpu_millis,
        expected_memory_bytes=selected.memory_bytes,
        expected_owner=selected.resource,
        expected_project=selected.binding.resource,
        expected_volumes=expected_volume_map(
            (("/home/vscode", selected.home_volume), ("/workspaces", selected.workspace_volume)),
            selected.extra_volumes,
        ),
        expected_config_mounts={
            cm.target_path: (cm.source_path, cm.selinux_mode) for cm in selected.config_mounts
        },
        expected_config_revision=service_config_revision(selected.config_mounts),
        periphery=periphery,
        trusted_systemd=selected.trusted_systemd,
        ready=ready,
    )


__all__ = [
    "CONTRACT",
    "MAX_RESPONSE",
    "CompanionServiceSpec",
    "ConfigMountSpec",
    "KomodoProjectCensus",
    "KomodoWorkloadOwner",
    "KomodoWorkloadSelection",
    "VolumeMountSpec",
    "object_id",
    "server_identity",
    "volume_identity",
]
