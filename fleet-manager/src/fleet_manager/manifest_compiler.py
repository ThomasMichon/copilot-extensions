"""Kubernetes-style multi-document fleet manifest compiler with zero host mutations."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .komodo_roles import KomodoRoleProvider
from .loadout_templates import (
    SERVICE_REF_TO_TEMPLATE_ID,
    service_template_by_id,
)
from .manifest_parser import (
    ALLOWED_CONTAINER_RUNTIMES,
    ALLOWED_FEDERATION_CLIENTS,
    ALLOWED_RETENTION_POLICIES,
    ALLOWED_ROLE_CLASSES,
    CAPACITY_DIMENSIONS,
    COMPILED_SCHEMA,
    COMPILED_VERSION,
    MANIFEST_API_VERSION,
    SUPPORTED_KINDS,
    check_no_plaintext_secrets,
    parse_manifest_documents,
    validate_capacity_block,
    validate_credentials,
    validate_external_exposure,
    validate_freeform_mapping,
    validate_host_mounts,
    validate_immutable_image,
    validate_metadata,
    validate_resources,
    validate_secrets,
    validate_volumes,
)
from .planning import (
    MAX_BYTES,
    MAX_ITEMS,
    PlanError,
    boolean,
    canonical,
    digest,
    integer,
)
from .role_bindings import (
    ProviderInstance,
    RoleBinding,
    fields,
    parse_bindings,
    reference,
)

__all__ = [
    "ALLOWED_CONTAINER_RUNTIMES",
    "ALLOWED_FEDERATION_CLIENTS",
    "ALLOWED_RETENTION_POLICIES",
    "ALLOWED_ROLE_CLASSES",
    "CAPACITY_DIMENSIONS",
    "COMPILED_SCHEMA",
    "COMPILED_VERSION",
    "MANIFEST_API_VERSION",
    "SUPPORTED_KINDS",
    "build_role_bindings",
    "compile_manifest",
    "compile_manifest_documents",
    "compile_manifest_file",
    "parse_manifest_documents",
    "validate_cross_resource_invariants",
]

_RELEASE_LOCK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z")
_SERVICE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,127}\Z")
_PATH_PREFIX = re.compile(r"^/[A-Za-z0-9._~/-]{0,255}\Z")


def _compile_fleet(name: str, metadata: dict[str, object], raw_spec: object) -> dict[str, object]:
    spec = fields(raw_spec, {"controller", "releaseLock", "deploymentManager"}, {"description"})
    controller = reference(spec["controller"], "Fleet.spec.controller")
    release_lock = spec["releaseLock"]
    if not isinstance(release_lock, str) or not _RELEASE_LOCK.fullmatch(release_lock):
        raise PlanError("Fleet.spec.releaseLock must be a bounded release reference")
    dm = fields(spec["deploymentManager"], {"provider", "substrateRef"})
    result: dict[str, object] = {
        "name": name,
        "metadata": metadata,
        "controller": controller,
        "release_lock": release_lock,
        "deployment_manager": {
            "provider": reference(dm["provider"], "Fleet.spec.deploymentManager.provider"),
            "substrate_ref": reference(dm["substrateRef"], "Fleet.spec.deploymentManager.substrateRef"),
        },
    }
    if "description" in spec:
        desc = spec["description"]
        if not isinstance(desc, str) or len(desc) > 512:
            raise PlanError("Fleet.spec.description must be a bounded string")
        check_no_plaintext_secrets(desc)
        result["description"] = desc
    return result


def _compile_machine(name: str, metadata: dict[str, object], raw_spec: object) -> dict[str, object]:
    spec = fields(
        raw_spec,
        {"substrate", "os", "containerRuntime", "roleClass", "capacity"},
        {"periphery", "physicalHost"},
    )
    substrate = reference(spec["substrate"], "Machine.spec.substrate")
    os_name = reference(spec["os"], "Machine.spec.os")
    runtime = spec["containerRuntime"]
    if not isinstance(runtime, str):
        raise PlanError("Machine.spec.containerRuntime must be a string")
    if runtime.lower() == "docker":
        raise PlanError(
            "docker containerRuntime is explicitly refused; use podman-rootless-systemd, podman-wsl, or none"
        )
    if runtime not in ALLOWED_CONTAINER_RUNTIMES:
        raise PlanError("unsupported Machine.spec.containerRuntime")
    role_class = spec["roleClass"]
    if not isinstance(role_class, str) or role_class not in ALLOWED_ROLE_CLASSES:
        raise PlanError("unsupported Machine.spec.roleClass")
    capacity = validate_capacity_block(spec["capacity"], "Machine.spec.capacity")
    periphery: dict[str, object] = {"requires_cold_boot_keeper": False}
    if "periphery" in spec:
        raw_periphery = fields(
            spec["periphery"],
            set(),
            {"requiresColdBootKeeper", "managedBy", "networkZone", "systemdLinger", "wslDistro"},
        )
        if "requiresColdBootKeeper" in raw_periphery:
            boolean(raw_periphery["requiresColdBootKeeper"], "periphery.requiresColdBootKeeper")
            periphery["requires_cold_boot_keeper"] = raw_periphery["requiresColdBootKeeper"]
        if "systemdLinger" in raw_periphery:
            boolean(raw_periphery["systemdLinger"], "periphery.systemdLinger")
            periphery["systemd_linger"] = raw_periphery["systemdLinger"]
        for src_key, dst_key in (
            ("managedBy", "managed_by"),
            ("networkZone", "network_zone"),
            ("wslDistro", "wsl_distro"),
        ):
            if src_key in raw_periphery:
                periphery[dst_key] = reference(raw_periphery[src_key], f"periphery.{src_key}")
    physical_host: str | None = None
    if "physicalHost" in spec and spec["physicalHost"] is not None:
        physical_host = reference(spec["physicalHost"], "Machine.spec.physicalHost")
    return {
        "name": name,
        "metadata": metadata,
        "substrate": substrate,
        "os": os_name,
        "container_runtime": runtime,
        "role_class": role_class,
        "periphery": periphery,
        "physical_host": physical_host,
        "capacity": capacity,
    }


def _compile_service_deployment(
    name: str,
    metadata: dict[str, object],
    raw_spec: object,
) -> dict[str, object]:
    spec = fields(
        raw_spec,
        {"role", "serviceRef", "placement", "resources"},
        {
            "gateway", "storage", "secrets", "credentials", "config",
            "image", "externalExposure", "dependsOn",
        },
    )
    role = reference(spec["role"], "ServiceDeployment.spec.role")
    service_ref = spec["serviceRef"]
    if (
        not isinstance(service_ref, str)
        or not _SERVICE_REF.fullmatch(service_ref)
        or ".." in service_ref.split("/")
    ):
        raise PlanError("ServiceDeployment.spec.serviceRef must be a bounded service reference")
    template_id = SERVICE_REF_TO_TEMPLATE_ID.get(service_ref)
    placement = fields(spec["placement"], {"machine"})
    machine = reference(placement["machine"], "ServiceDeployment.spec.placement.machine")
    resources = validate_resources(spec["resources"], "ServiceDeployment.spec.resources")

    gateway: dict[str, object] | None = None
    gateway_external = False
    if "gateway" in spec and spec["gateway"] is not None:
        raw_gw = fields(spec["gateway"], {"slot", "pathPrefix"}, {"externalExposure"})
        slot = reference(raw_gw["slot"], "ServiceDeployment.spec.gateway.slot")
        path_prefix = raw_gw["pathPrefix"]
        if (
            not isinstance(path_prefix, str)
            or not _PATH_PREFIX.fullmatch(path_prefix)
            or ".." in path_prefix.split("/")
        ):
            raise PlanError("ServiceDeployment.spec.gateway.pathPrefix must be a normalized URL path")
        gw_ext = raw_gw.get("externalExposure", False)
        boolean(gw_ext, "gateway.externalExposure")
        assert isinstance(gw_ext, bool)
        gateway_external = gw_ext
        gateway = {"slot": slot, "path_prefix": path_prefix, "external_exposure": gw_ext}

    storage: dict[str, object] = {"generation_policy": "preserve-on-delete", "volumes": []}
    if "storage" in spec and spec["storage"] is not None:
        raw_storage = fields(spec["storage"], {"generationPolicy", "volumes"})
        gen_policy = raw_storage["generationPolicy"]
        if not isinstance(gen_policy, str) or gen_policy not in ALLOWED_RETENTION_POLICIES:
            raise PlanError("unsupported ServiceDeployment.spec.storage.generationPolicy")
        volumes = validate_volumes(
            raw_storage["volumes"],
            default_retention=gen_policy,
            label="ServiceDeployment.spec.storage.volumes",
        )
        storage = {"generation_policy": gen_policy, "volumes": volumes}

    secrets = validate_secrets(spec["secrets"]) if "secrets" in spec else {}
    credentials = (
        validate_credentials(spec["credentials"], "ServiceDeployment.spec.credentials")
        if "credentials" in spec
        else {}
    )
    config = (
        validate_freeform_mapping(spec["config"], "ServiceDeployment.spec.config")
        if "config" in spec
        else {}
    )
    image: str | None = None
    if "image" in spec and spec["image"] is not None:
        image = validate_immutable_image(spec["image"], "ServiceDeployment.spec.image")

    ext_spec = (
        validate_external_exposure(spec["externalExposure"])
        if "externalExposure" in spec
        else {"enabled": False, "ports": [], "hostname": None}
    )
    if gateway_external:
        ext_spec["enabled"] = True

    depends_on: list[str] = []
    if "dependsOn" in spec:
        raw_deps = spec["dependsOn"]
        if not isinstance(raw_deps, list) or len(raw_deps) > MAX_ITEMS:
            raise PlanError("ServiceDeployment.spec.dependsOn must be a bounded list")
        dep_names = [reference(dep, "ServiceDeployment.spec.dependsOn") for dep in raw_deps]
        if len(set(dep_names)) != len(dep_names):
            raise PlanError("ServiceDeployment.spec.dependsOn must not contain duplicates")
        depends_on = sorted(dep_names)

    return {
        "name": name,
        "metadata": metadata,
        "role": role,
        "service_ref": service_ref,
        "template_id": template_id,
        "builtin_template": template_id is not None,
        "placement": {"machine": machine},
        "gateway": gateway,
        "storage": storage,
        "secrets": secrets,
        "credentials": credentials,
        "config": config,
        "image": image,
        "external_exposure": ext_spec,
        "resources": resources,
        "depends_on": depends_on,
    }


def _compile_persistent_container(
    name: str,
    metadata: dict[str, object],
    raw_spec: object,
) -> dict[str, object]:
    spec = fields(
        raw_spec,
        {"placement", "image", "policyClass", "resources"},
        {"volumes", "privileged", "hostMounts", "externalExposure", "secrets", "credentials", "config"},
    )
    placement = fields(spec["placement"], {"machine"})
    machine = reference(placement["machine"], "PersistentContainer.spec.placement.machine")
    image = validate_immutable_image(spec["image"], "PersistentContainer.spec.image")
    policy_class = reference(spec["policyClass"], "PersistentContainer.spec.policyClass")
    resources = validate_resources(spec["resources"], "PersistentContainer.spec.resources")
    volumes = (
        validate_volumes(
            spec["volumes"],
            default_retention="preserve-on-delete",
            label="PersistentContainer.spec.volumes",
        )
        if "volumes" in spec
        else []
    )
    privileged = spec.get("privileged", False)
    boolean(privileged, "PersistentContainer.spec.privileged")
    host_mounts = validate_host_mounts(spec["hostMounts"]) if "hostMounts" in spec else []
    ext_spec = (
        validate_external_exposure(spec["externalExposure"])
        if "externalExposure" in spec
        else {"enabled": False, "ports": [], "hostname": None}
    )
    secrets = validate_secrets(spec["secrets"]) if "secrets" in spec else {}
    credentials = (
        validate_credentials(spec["credentials"], "PersistentContainer.spec.credentials")
        if "credentials" in spec
        else {}
    )
    config = (
        validate_freeform_mapping(spec["config"], "PersistentContainer.spec.config")
        if "config" in spec
        else {}
    )
    return {
        "name": name,
        "metadata": metadata,
        "placement": {"machine": machine},
        "image": image,
        "policy_class": policy_class,
        "volumes": volumes,
        "resources": resources,
        "privileged": privileged,
        "host_mounts": host_mounts,
        "external_exposure": ext_spec,
        "secrets": secrets,
        "credentials": credentials,
        "config": config,
    }


def _compile_host_federation(
    name: str,
    metadata: dict[str, object],
    raw_spec: object,
) -> dict[str, object]:
    spec = fields(raw_spec, {"selector", "vault", "clients"}, {"description"})
    selector = fields(spec["selector"], {"machines"})
    raw_machines = selector["machines"]
    if not isinstance(raw_machines, list) or not raw_machines or len(raw_machines) > MAX_ITEMS:
        raise PlanError("HostFederation.spec.selector.machines must be a non-empty bounded list")
    selected_machines = [reference(m, "HostFederation selector machine") for m in raw_machines]
    if len(set(selected_machines)) != len(selected_machines):
        raise PlanError("HostFederation.spec.selector.machines must not contain duplicates")

    raw_vault = fields(spec["vault"], {"runtimeProfile", "scheduledTask", "relayRoles"})
    runtime_profile = reference(raw_vault["runtimeProfile"], "HostFederation.spec.vault.runtimeProfile")
    scheduled_task_raw = raw_vault["scheduledTask"]
    scheduled_task: bool | str
    if type(scheduled_task_raw) is bool:
        scheduled_task = scheduled_task_raw
    elif isinstance(scheduled_task_raw, str):
        scheduled_task = reference(scheduled_task_raw, "HostFederation.spec.vault.scheduledTask")
    else:
        raise PlanError("HostFederation.spec.vault.scheduledTask must be boolean or identifier")
    raw_roles = raw_vault["relayRoles"]
    relay_role_names: list[str] = []
    relay_machines: list[str] = []
    if isinstance(raw_roles, list):
        if len(raw_roles) > MAX_ITEMS:
            raise PlanError("HostFederation.spec.vault.relayRoles must be a bounded list")
        relay_role_names = [reference(r, "HostFederation relayRole") for r in raw_roles]
        if len(set(relay_role_names)) != len(relay_role_names):
            raise PlanError("HostFederation.spec.vault.relayRoles must not contain duplicates")
    elif isinstance(raw_roles, dict):
        relay_spec = fields(raw_roles, set(), {"roles", "machines"})
        if not relay_spec:
            raise PlanError("HostFederation.spec.vault.relayRoles mapping must not be empty")
        if "roles" in relay_spec:
            r_list = relay_spec["roles"]
            if not isinstance(r_list, list) or len(r_list) > MAX_ITEMS:
                raise PlanError("HostFederation.spec.vault.relayRoles.roles must be a bounded list")
            relay_role_names = [reference(r, "HostFederation relayRole") for r in r_list]
            if len(set(relay_role_names)) != len(relay_role_names):
                raise PlanError("HostFederation.spec.vault.relayRoles.roles must not contain duplicates")
        if "machines" in relay_spec:
            m_list = relay_spec["machines"]
            if not isinstance(m_list, list) or len(m_list) > MAX_ITEMS:
                raise PlanError("HostFederation.spec.vault.relayRoles.machines must be a bounded list")
            relay_machines = [reference(m, "HostFederation relay machine") for m in m_list]
            if len(set(relay_machines)) != len(relay_machines):
                raise PlanError("HostFederation.spec.vault.relayRoles.machines must not contain duplicates")
    else:
        raise PlanError("HostFederation.spec.vault.relayRoles must be a list or mapping")

    raw_clients = spec["clients"]
    if not isinstance(raw_clients, dict) or not raw_clients:
        raise PlanError("HostFederation.spec.clients must be a non-empty mapping")
    if set(raw_clients) - ALLOWED_FEDERATION_CLIENTS:
        raise PlanError("HostFederation.spec.clients has unsupported client keys")
    clients: dict[str, dict[str, object]] = {}
    for client_name in sorted(raw_clients):
        client_val = raw_clients[client_name]
        if type(client_val) is bool:
            clients[client_name] = {"enabled": client_val, "credentials": {}}
        else:
            entry = fields(
                client_val, {"enabled"}, {"endpointRef", "gatewaySlot", "credentials", "config"}
            )
            boolean(entry["enabled"], f"HostFederation.spec.clients.{client_name}.enabled")
            client_out: dict[str, object] = {"enabled": entry["enabled"]}
            if "endpointRef" in entry:
                client_out["endpoint_ref"] = reference(entry["endpointRef"], "client endpointRef")
            if "gatewaySlot" in entry:
                client_out["gateway_slot"] = reference(entry["gatewaySlot"], "client gatewaySlot")
            client_out["credentials"] = (
                validate_credentials(entry["credentials"], "client credentials")
                if "credentials" in entry
                else {}
            )
            if "config" in entry:
                client_out["config"] = validate_freeform_mapping(entry["config"], "client config")
            clients[client_name] = client_out

    result: dict[str, object] = {
        "name": name,
        "metadata": metadata,
        "selector": {"machines": sorted(selected_machines)},
        "vault": {
            "runtime_profile": runtime_profile,
            "scheduled_task": scheduled_task,
            "relay_roles": {
                "roles": sorted(relay_role_names),
                "machines": sorted(relay_machines),
            },
        },
        "clients": clients,
    }
    if "description" in spec:
        desc = spec["description"]
        if not isinstance(desc, str) or len(desc) > 512:
            raise PlanError("HostFederation.spec.description must be a bounded string")
        check_no_plaintext_secrets(desc)
        result["description"] = desc
    return result


def _validate_service_dependencies(service_deployments: Mapping[str, dict[str, Any]]) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visiting:
            raise PlanError("ServiceDeployment dependency cycle detected")
        if name in visited:
            return
        if name not in service_deployments:
            raise PlanError("ServiceDeployment dependsOn references an undeclared deployment")
        visiting.add(name)
        for dep in service_deployments[name]["depends_on"]:
            visit(dep)
        visiting.remove(name)
        visited.add(name)

    for dep_name in sorted(service_deployments):
        visit(dep_name)


def build_role_bindings(
    fleet: Mapping[str, Any],
    service_deployments: Mapping[str, dict[str, Any]],
) -> dict[str, object]:
    fleet_name = str(fleet["name"])
    dm = fleet["deployment_manager"]
    provider_name = str(dm["provider"])
    provider = ProviderInstance(
        name=provider_name,
        implementation=provider_name,
        instance_ref=str(dm["substrate_ref"]),
        target=str(fleet["controller"]),
        configuration_ref=f"{fleet_name}-manager-config",
        bootstrap_ref=f"{fleet_name}-bootstrap",
    )
    providers_dict: dict[str, dict[str, str]] = {
        provider.name: {
            "implementation": provider.implementation,
            "instance_ref": provider.instance_ref,
            "target": provider.target,
            "configuration_ref": provider.configuration_ref,
            "bootstrap_ref": provider.bootstrap_ref,
        },
    }
    provider_capabilities = KomodoRoleProvider.contract.capabilities
    name_to_role = {dep_name: str(dep["role"]) for dep_name, dep in service_deployments.items()}
    bindings_dict: dict[str, dict[str, str | list[str]]] = {}
    for dep_name in sorted(service_deployments, key=lambda n: name_to_role[n]):
        dep = service_deployments[dep_name]
        role_id = name_to_role[dep_name]
        template_id = dep["template_id"]
        template = service_template_by_id(template_id) if isinstance(template_id, str) else None
        if template is not None:
            implementation = str(template["configuration"]["adapter"])
            artifact_ref = str(template["id"])
        else:
            implementation = "container.service"
            artifact_ref = f"{dep_name}-artifact"
        translated_deps = tuple(sorted(name_to_role[d] for d in dep["depends_on"]))
        binding = RoleBinding(
            role=role_id,
            implementation=implementation,
            provider=provider.name,
            target=str(dep["placement"]["machine"]),
            resource=f"{dep_name}-stack",
            artifact_ref=artifact_ref,
            configuration_ref=f"{dep_name}-config",
            key_refs=tuple(sorted(str(k) for k in dep["secrets"])),
            requires=provider_capabilities,
            depends_on=translated_deps,
        )
        exported = binding.as_dict()
        exported.pop("role")
        bindings_dict[binding.role] = exported

    document: dict[str, object] = {
        "schema": "fleet-manager.role-bindings",
        "version": 1,
        "providers": providers_dict,
        "bindings": bindings_dict,
    }
    parse_bindings(document, require_assignment=bool(bindings_dict))
    return document


def validate_cross_resource_invariants(
    fleet: Mapping[str, Any],
    machines: Mapping[str, dict[str, Any]],
    service_deployments: Mapping[str, dict[str, Any]],
    persistent_containers: Mapping[str, dict[str, Any]],
    host_federations: Mapping[str, dict[str, Any]],
) -> dict[str, dict[str, object]]:
    """Enforce cross-resource invariants (controller, placement, WSL keeper, capacity, federation)."""
    if str(fleet["controller"]) not in machines:
        raise PlanError("Fleet.spec.controller references an undeclared Machine")
    _validate_service_dependencies(service_deployments)

    seen_roles: set[str] = set()
    gateway_slots: set[str] = set()
    gateway_prefixes: set[str] = set()
    machine_requested: dict[str, dict[str, int]] = {
        m: {dim: 0 for dim in CAPACITY_DIMENSIONS} for m in machines
    }
    machine_limits: dict[str, dict[str, int]] = {
        m: {dim: 0 for dim in CAPACITY_DIMENSIONS} for m in machines
    }
    machine_volume_disk: dict[str, int] = {m: 0 for m in machines}
    wsl_workload_hosts: set[str] = set()

    for dep in service_deployments.values():
        role_id = str(dep["role"])
        if role_id in seen_roles:
            raise PlanError("duplicate ServiceDeployment spec.role")
        seen_roles.add(role_id)
        target = str(dep["placement"]["machine"])
        if target not in machines:
            raise PlanError("ServiceDeployment targets an undeclared Machine")
        runtime = str(machines[target]["container_runtime"])
        if runtime == "none":
            raise PlanError("cannot place ServiceDeployment on a Machine with containerRuntime 'none'")
        if runtime == "podman-wsl":
            wsl_workload_hosts.add(target)
        gw = dep["gateway"]
        if gw is not None:
            slot = str(gw["slot"])
            prefix = str(gw["path_prefix"])
            if slot in gateway_slots:
                raise PlanError("duplicate ServiceDeployment gateway slot")
            if prefix in gateway_prefixes:
                raise PlanError("duplicate ServiceDeployment gateway pathPrefix")
            gateway_slots.add(slot)
            gateway_prefixes.add(prefix)
        for dim in CAPACITY_DIMENSIONS:
            machine_requested[target][dim] += int(dep["resources"]["requests"][dim])
            machine_limits[target][dim] += int(dep["resources"]["limits"][dim])
        vol_disk = sum(int(vol.get("size_gib", 0)) for vol in dep["storage"]["volumes"])
        machine_volume_disk[target] += vol_disk
        machine_requested[target]["diskGiB"] += vol_disk
        machine_limits[target]["diskGiB"] += vol_disk

    for container in persistent_containers.values():
        target = str(container["placement"]["machine"])
        if target not in machines:
            raise PlanError("PersistentContainer targets an undeclared Machine")
        runtime = str(machines[target]["container_runtime"])
        if runtime == "none":
            raise PlanError("cannot place PersistentContainer on a Machine with containerRuntime 'none'")
        if runtime == "podman-wsl":
            wsl_workload_hosts.add(target)
        for dim in CAPACITY_DIMENSIONS:
            machine_requested[target][dim] += int(container["resources"]["requests"][dim])
            machine_limits[target][dim] += int(container["resources"]["limits"][dim])
        vol_disk = sum(int(vol.get("size_gib", 0)) for vol in container["volumes"])
        machine_volume_disk[target] += vol_disk
        machine_requested[target]["diskGiB"] += vol_disk
        machine_limits[target]["diskGiB"] += vol_disk

    for target in sorted(wsl_workload_hosts):
        if machines[target]["periphery"].get("requires_cold_boot_keeper") is not True:
            raise PlanError(
                "podman-wsl Machine hosting workloads must declare periphery.requiresColdBootKeeper: true"
            )

    capacity_summary: dict[str, dict[str, object]] = {}
    for m_name in sorted(machines):
        cap = machines[m_name]["capacity"]
        req = machine_requested[m_name]
        lim = machine_limits[m_name]
        remaining: dict[str, int] = {}
        for dim in CAPACITY_DIMENSIONS:
            integer(req[dim], f"requested {dim}")
            integer(lim[dim], f"limit {dim}")
            if req[dim] > cap[dim]:
                raise PlanError(f"machine capacity exceeded for {dim}")
            remaining[dim] = cap[dim] - req[dim]
        capacity_summary[m_name] = {
            "capacity": dict(cap),
            "requested": dict(req),
            "limits": dict(lim),
            "remaining": remaining,
            "volume_disk_gib": machine_volume_disk[m_name],
        }

    for fed in host_federations.values():
        for m_name in fed["selector"]["machines"]:
            if m_name not in machines:
                raise PlanError("HostFederation selector references an undeclared Machine")
        for m_name in fed["vault"]["relay_roles"]["machines"]:
            if m_name not in machines:
                raise PlanError("HostFederation vault.relayRoles.machines references an undeclared Machine")

    return capacity_summary


def compile_manifest_documents(documents: Sequence[object]) -> dict[str, Any]:
    """Validate and deterministically compile parsed fleet manifest resource documents."""
    if not documents or len(documents) > MAX_ITEMS:
        raise PlanError("manifest must contain between 1 and 256 resource documents")

    seen_ids: set[tuple[str, str]] = set()
    fleets: dict[str, dict[str, Any]] = {}
    machines: dict[str, dict[str, Any]] = {}
    service_deployments: dict[str, dict[str, Any]] = {}
    persistent_containers: dict[str, dict[str, Any]] = {}
    host_federations: dict[str, dict[str, Any]] = {}

    for raw_doc in documents:
        doc = fields(raw_doc, {"apiVersion", "kind", "metadata", "spec"})
        if doc["apiVersion"] != MANIFEST_API_VERSION:
            raise PlanError("unsupported manifest apiVersion")
        kind = doc["kind"]
        if not isinstance(kind, str) or kind not in SUPPORTED_KINDS:
            raise PlanError("unsupported manifest resource kind")
        metadata = validate_metadata(doc["metadata"])
        name = str(metadata["name"])
        identity = (kind, name)
        if identity in seen_ids:
            raise PlanError("duplicate manifest resource (kind, metadata.name)")
        seen_ids.add(identity)

        if kind == "Fleet":
            fleets[name] = _compile_fleet(name, metadata, doc["spec"])
        elif kind == "Machine":
            machines[name] = _compile_machine(name, metadata, doc["spec"])
        elif kind == "ServiceDeployment":
            service_deployments[name] = _compile_service_deployment(name, metadata, doc["spec"])
        elif kind == "PersistentContainer":
            persistent_containers[name] = _compile_persistent_container(name, metadata, doc["spec"])
        elif kind == "HostFederation":
            host_federations[name] = _compile_host_federation(name, metadata, doc["spec"])

    if len(fleets) != 1:
        raise PlanError("manifest must declare exactly one Fleet resource")
    if not machines:
        raise PlanError("manifest must declare at least one Machine resource")

    fleet = next(iter(fleets.values()))
    capacity_summary = validate_cross_resource_invariants(
        fleet,
        machines,
        service_deployments,
        persistent_containers,
        host_federations,
    )
    role_bindings = build_role_bindings(fleet, service_deployments)
    compiled: dict[str, Any] = {
        "schema": COMPILED_SCHEMA,
        "version": COMPILED_VERSION,
        "api_version": MANIFEST_API_VERSION,
        "fleet": fleet,
        "machines": {k: machines[k] for k in sorted(machines)},
        "service_deployments": {k: service_deployments[k] for k in sorted(service_deployments)},
        "persistent_containers": {k: persistent_containers[k] for k in sorted(persistent_containers)},
        "host_federations": {k: host_federations[k] for k in sorted(host_federations)},
        "capacity_summary": capacity_summary,
        "role_bindings": role_bindings,
    }
    compiled["canonical_digest"] = digest(compiled, output=True)
    canonical(compiled, output=True)
    return compiled


def compile_manifest(raw: str | bytes) -> dict[str, Any]:
    """Parse and compile a multi-document YAML or JSON fleet manifest."""
    return compile_manifest_documents(parse_manifest_documents(raw))


def compile_manifest_file(path: Path) -> dict[str, Any]:
    """Read, parse, and compile a fleet manifest file without side effects."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    except OSError:
        raise PlanError("manifest file could not be read") from None
    return compile_manifest(raw)
