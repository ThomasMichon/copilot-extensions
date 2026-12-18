"""Standing-policy admission diff for compiled declarative fleet manifests."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .loadout_templates import SERVICE_REF_TO_TEMPLATE_ID
from .manifest_compiler import (
    ALLOWED_CONTAINER_RUNTIMES,
    ALLOWED_FEDERATION_CLIENTS,
    ALLOWED_RETENTION_POLICIES,
    ALLOWED_ROLE_CLASSES,
    COMPILED_SCHEMA,
    COMPILED_VERSION,
    MANIFEST_API_VERSION,
    build_role_bindings,
    compile_manifest,
    validate_cross_resource_invariants,
)
from .manifest_parser import (
    check_no_plaintext_secrets,
    validate_capacity_block,
    validate_credentials,
    validate_immutable_image,
    validate_metadata,
    validate_mount_path,
    validate_resources,
    validate_secrets,
)
from .planning import (
    MAX_BYTES,
    MAX_ITEMS,
    PlanError,
    boolean,
    canonical,
    decode,
    digest,
    identifier,
    integer,
)
from .role_bindings import fields, reference

ADMISSION_SCHEMA = "fleet-manager.admission-decision"
ADMISSION_VERSION = 1

REASON_PRIVILEGED_CONTAINER = "privileged_container"
REASON_HOST_SENSITIVE_MOUNT = "host_sensitive_mount"
REASON_NEW_EXTERNAL_EXPOSURE = "new_external_exposure"
REASON_NEW_CREDENTIAL_GRANT = "new_credential_grant"
REASON_VOLUME_DELETION_REQUESTED = "volume_deletion_requested"
REASON_UNAPPROVED_POLICY_CLASS = "unapproved_policy_class"
REASON_UNAPPROVED_IMAGE_OVERRIDE = "unapproved_image_override"
REASON_NEW_MACHINE_ENROLLMENT = "new_machine_enrollment"
REASON_FLEET_CONTROL_PLANE_CHANGE = "fleet_control_plane_change"

APPROVED_CONTAINER_POLICY_CLASS = "unprivileged-approved"

_HEX_REVISION = re.compile(r"^[0-9a-fA-F]{7,64}\Z")
_IMMUTABLE_DIGEST_SUFFIX = re.compile(r"@sha256:[0-9a-f]{64}\Z")
_MACHINE_IDENTITY_FIELDS = (
    "substrate",
    "physical_host",
    "os",
    "role_class",
    "container_runtime",
)

_COMPILED_REQUIRED_KEYS = frozenset({
    "schema",
    "version",
    "api_version",
    "fleet",
    "machines",
    "service_deployments",
    "persistent_containers",
    "host_federations",
    "capacity_summary",
    "role_bindings",
    "canonical_digest",
})


@dataclass(frozen=True)
class AdmissionItem:
    kind: str
    name: str
    action: str
    classification: str
    reasons: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "name": self.name,
            "action": self.action,
            "classification": self.classification,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class AdmissionDecision:
    status: str
    source_revision: str
    source_dirty: bool
    previous_digest: str | None
    candidate_digest: str
    admitted_standing: tuple[AdmissionItem, ...]
    requires_explicit_approval: tuple[AdmissionItem, ...]
    reason_codes: tuple[str, ...]

    @property
    def standing_admitted(self) -> bool:
        return self.status == "admitted_standing"

    def as_dict(self) -> dict[str, object]:
        result: dict[str, object] = {
            "schema": ADMISSION_SCHEMA,
            "version": ADMISSION_VERSION,
            "status": self.status,
            "source_revision": self.source_revision,
            "source_dirty": self.source_dirty,
            "previous_digest": self.previous_digest,
            "candidate_digest": self.candidate_digest,
            "admitted_standing": [item.as_dict() for item in self.admitted_standing],
            "requires_explicit_approval": [
                item.as_dict() for item in self.requires_explicit_approval
            ],
            "reason_codes": list(self.reason_codes),
            "mutations_performed": False,
        }
        result["canonical_digest"] = digest(result, output=True)
        canonical(result, output=True)
        return result


def _validate_compiled_volumes(raw: object, label: str) -> None:
    if not isinstance(raw, list) or len(raw) > MAX_ITEMS:
        raise PlanError(f"{label} must be a bounded list")
    for vol in raw:
        entry = fields(
            vol,
            {"name", "mount_path", "retention_policy", "read_only", "delete_on_remove"},
            {"size_gib"},
        )
        reference(entry["name"], f"{label}.name")
        mount_path = entry["mount_path"]
        if not isinstance(mount_path, str) or not mount_path.startswith("/"):
            raise PlanError(f"{label}.mount_path must be an absolute path")
        retention = entry["retention_policy"]
        if not isinstance(retention, str) or retention not in ALLOWED_RETENTION_POLICIES:
            raise PlanError(f"{label}.retention_policy is unsupported")
        boolean(entry["read_only"], f"{label}.read_only")
        boolean(entry["delete_on_remove"], f"{label}.delete_on_remove")
        if "size_gib" in entry:
            integer(entry["size_gib"], f"{label}.size_gib", minimum=1)


def _validate_compiled_external_exposure(raw: object, label: str) -> None:
    entry = fields(raw, {"enabled", "ports", "hostname"})
    boolean(entry["enabled"], f"{label}.enabled")
    ports = entry["ports"]
    if not isinstance(ports, list) or len(ports) > 32:
        raise PlanError(f"{label}.ports must be a bounded list")
    for port in ports:
        integer(port, f"{label}.ports[]", minimum=1, maximum=65535)
    hostname = entry["hostname"]
    if hostname is not None:
        identifier(hostname, f"{label}.hostname")


def _validate_compiled_fleet(raw: object, label: str) -> None:
    fleet = fields(
        raw,
        {"name", "metadata", "controller", "release_lock", "deployment_manager"},
        {"description"},
    )
    name = reference(fleet["name"], f"{label}.fleet.name")
    meta = validate_metadata(fleet["metadata"])
    if meta["name"] != name:
        raise PlanError(f"{label}.fleet metadata.name mismatch")
    reference(fleet["controller"], f"{label}.fleet.controller")
    if not isinstance(fleet["release_lock"], str) or not fleet["release_lock"]:
        raise PlanError(f"{label}.fleet.release_lock must be a non-empty string")
    dm = fields(fleet["deployment_manager"], {"provider", "substrate_ref"})
    reference(dm["provider"], f"{label}.fleet.deployment_manager.provider")
    reference(dm["substrate_ref"], f"{label}.fleet.deployment_manager.substrate_ref")
    if "description" in fleet:
        if not isinstance(fleet["description"], str):
            raise PlanError(f"{label}.fleet.description must be a string")
        check_no_plaintext_secrets(fleet["description"])


def _validate_compiled_machines(raw: object, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or not raw or len(raw) > MAX_ITEMS:
        raise PlanError(f"{label}.machines must be a non-empty bounded mapping")
    for key, val in raw.items():
        m_name = reference(key, f"{label}.machines key")
        entry = fields(
            val,
            {
                "name", "metadata", "substrate", "os", "container_runtime",
                "role_class", "periphery", "physical_host", "capacity",
            },
        )
        if entry["name"] != m_name:
            raise PlanError(f"{label}.machines name mismatch")
        validate_metadata(entry["metadata"])
        reference(entry["substrate"], f"{label}.machines.substrate")
        reference(entry["os"], f"{label}.machines.os")
        runtime = entry["container_runtime"]
        if not isinstance(runtime, str) or runtime not in ALLOWED_CONTAINER_RUNTIMES:
            raise PlanError(f"{label}.machines.container_runtime is unsupported")
        role_class = entry["role_class"]
        if not isinstance(role_class, str) or role_class not in ALLOWED_ROLE_CLASSES:
            raise PlanError(f"{label}.machines.role_class is unsupported")
        periphery = fields(
            entry["periphery"],
            {"requires_cold_boot_keeper"},
            {"managed_by", "network_zone", "systemd_linger", "wsl_distro"},
        )
        boolean(periphery["requires_cold_boot_keeper"], f"{label}.machines.periphery.requires_cold_boot_keeper")
        if "systemd_linger" in periphery:
            boolean(periphery["systemd_linger"], f"{label}.machines.periphery.systemd_linger")
        for opt_key in ("managed_by", "network_zone", "wsl_distro"):
            if opt_key in periphery:
                reference(periphery[opt_key], f"{label}.machines.periphery.{opt_key}")
        if entry["physical_host"] is not None:
            reference(entry["physical_host"], f"{label}.machines.physical_host")
        validate_capacity_block(entry["capacity"], f"{label}.machines.capacity")
    return raw


def _validate_compiled_services(raw: object, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or len(raw) > MAX_ITEMS:
        raise PlanError(f"{label}.service_deployments must be a bounded mapping")
    for key, val in raw.items():
        dep_name = reference(key, f"{label}.service_deployments key")
        entry = fields(
            val,
            {
                "name", "metadata", "role", "service_ref", "template_id",
                "builtin_template", "placement", "gateway", "storage",
                "secrets", "credentials", "config", "image", "external_exposure",
                "resources", "depends_on",
            },
        )
        if entry["name"] != dep_name:
            raise PlanError(f"{label}.service_deployments name mismatch")
        validate_metadata(entry["metadata"])
        reference(entry["role"], f"{label}.service_deployments.role")
        service_ref = entry["service_ref"]
        if not isinstance(service_ref, str) or not service_ref:
            raise PlanError(f"{label}.service_deployments.service_ref must be a string")
        if entry["template_id"] is not None:
            reference(entry["template_id"], f"{label}.service_deployments.template_id")
        boolean(entry["builtin_template"], f"{label}.service_deployments.builtin_template")
        expected_template_id = SERVICE_REF_TO_TEMPLATE_ID.get(service_ref)
        expected_builtin = expected_template_id is not None
        if entry["template_id"] != expected_template_id or entry["builtin_template"] is not expected_builtin:
            raise PlanError(f"{label}.service_deployments template provenance mismatch")
        placement = fields(entry["placement"], {"machine"})
        reference(placement["machine"], f"{label}.service_deployments.placement.machine")
        gw = entry["gateway"]
        if gw is not None:
            gw_entry = fields(gw, {"slot", "path_prefix", "external_exposure"})
            reference(gw_entry["slot"], f"{label}.service_deployments.gateway.slot")
            if not isinstance(gw_entry["path_prefix"], str) or not gw_entry["path_prefix"].startswith("/"):
                raise PlanError(f"{label}.service_deployments.gateway.path_prefix must be a URL path")
            boolean(gw_entry["external_exposure"], f"{label}.service_deployments.gateway.external_exposure")
        storage = fields(entry["storage"], {"generation_policy", "volumes"})
        gen_policy = storage["generation_policy"]
        if not isinstance(gen_policy, str) or gen_policy not in ALLOWED_RETENTION_POLICIES:
            raise PlanError(f"{label}.service_deployments.storage.generation_policy is unsupported")
        _validate_compiled_volumes(storage["volumes"], f"{label}.service_deployments.storage.volumes")
        validate_secrets(entry["secrets"])
        validate_credentials(entry["credentials"], f"{label}.service_deployments.credentials")
        if not isinstance(entry["config"], dict):
            raise PlanError(f"{label}.service_deployments.config must be a mapping")
        check_no_plaintext_secrets(entry["config"], allow_vault_uri=False)
        if entry["image"] is not None:
            validate_immutable_image(entry["image"], f"{label}.service_deployments.image")
        _validate_compiled_external_exposure(
            entry["external_exposure"], f"{label}.service_deployments.external_exposure"
        )
        validate_resources(entry["resources"], f"{label}.service_deployments.resources")
        deps = entry["depends_on"]
        if not isinstance(deps, list) or len(deps) > MAX_ITEMS:
            raise PlanError(f"{label}.service_deployments.depends_on must be a bounded list")
        for dep in deps:
            reference(dep, f"{label}.service_deployments.depends_on[]")
    return raw


def _validate_compiled_containers(raw: object, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or len(raw) > MAX_ITEMS:
        raise PlanError(f"{label}.persistent_containers must be a bounded mapping")
    for key, val in raw.items():
        c_name = reference(key, f"{label}.persistent_containers key")
        entry = fields(
            val,
            {
                "name", "metadata", "placement", "image", "policy_class",
                "volumes", "resources", "privileged", "host_mounts",
                "external_exposure", "secrets", "credentials", "config",
            },
        )
        if entry["name"] != c_name:
            raise PlanError(f"{label}.persistent_containers name mismatch")
        validate_metadata(entry["metadata"])
        placement = fields(entry["placement"], {"machine"})
        reference(placement["machine"], f"{label}.persistent_containers.placement.machine")
        validate_immutable_image(entry["image"], f"{label}.persistent_containers.image")
        reference(entry["policy_class"], f"{label}.persistent_containers.policy_class")
        _validate_compiled_volumes(entry["volumes"], f"{label}.persistent_containers.volumes")
        validate_resources(entry["resources"], f"{label}.persistent_containers.resources")
        boolean(entry["privileged"], f"{label}.persistent_containers.privileged")
        mounts = entry["host_mounts"]
        if not isinstance(mounts, list) or len(mounts) > MAX_ITEMS:
            raise PlanError(f"{label}.persistent_containers.host_mounts must be a bounded list")
        for mount in mounts:
            m_entry = fields(mount, {"host_path", "mount_path", "read_only"})
            validate_mount_path(m_entry["host_path"], f"{label}.persistent_containers.host_mounts.host_path")
            validate_mount_path(m_entry["mount_path"], f"{label}.persistent_containers.host_mounts.mount_path")
            boolean(m_entry["read_only"], f"{label}.persistent_containers.host_mounts.read_only")
        _validate_compiled_external_exposure(
            entry["external_exposure"], f"{label}.persistent_containers.external_exposure"
        )
        validate_secrets(entry["secrets"])
        validate_credentials(entry["credentials"], f"{label}.persistent_containers.credentials")
        if not isinstance(entry["config"], dict):
            raise PlanError(f"{label}.persistent_containers.config must be a mapping")
        check_no_plaintext_secrets(entry["config"], allow_vault_uri=False)
    return raw


def _validate_compiled_federations(raw: object, label: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or len(raw) > MAX_ITEMS:
        raise PlanError(f"{label}.host_federations must be a bounded mapping")
    for key, val in raw.items():
        f_name = reference(key, f"{label}.host_federations key")
        entry = fields(val, {"name", "metadata", "selector", "vault", "clients"}, {"description"})
        if entry["name"] != f_name:
            raise PlanError(f"{label}.host_federations name mismatch")
        validate_metadata(entry["metadata"])
        selector = fields(entry["selector"], {"machines"})
        sel_machines = selector["machines"]
        if not isinstance(sel_machines, list) or not sel_machines or len(sel_machines) > MAX_ITEMS:
            raise PlanError(f"{label}.host_federations.selector.machines invalid")
        for m in sel_machines:
            reference(m, f"{label}.host_federations.selector.machines[]")
        vault = fields(entry["vault"], {"runtime_profile", "scheduled_task", "relay_roles"})
        reference(vault["runtime_profile"], f"{label}.host_federations.vault.runtime_profile")
        st = vault["scheduled_task"]
        if type(st) is not bool:
            reference(st, f"{label}.host_federations.vault.scheduled_task")
        rr = fields(vault["relay_roles"], {"roles", "machines"})
        for sub_key in ("roles", "machines"):
            sub_list = rr[sub_key]
            if not isinstance(sub_list, list) or len(sub_list) > MAX_ITEMS:
                raise PlanError(f"{label}.host_federations.vault.relay_roles.{sub_key} invalid")
            for item in sub_list:
                reference(item, f"{label}.host_federations.vault.relay_roles.{sub_key}[]")
        clients = entry["clients"]
        if not isinstance(clients, dict) or not clients or set(clients) - ALLOWED_FEDERATION_CLIENTS:
            raise PlanError(f"{label}.host_federations.clients invalid")
        for c_name, c_val in clients.items():
            c_entry = fields(
                c_val,
                {"enabled", "credentials"},
                {"endpoint_ref", "gateway_slot", "config"},
            )
            boolean(c_entry["enabled"], f"{label}.host_federations.clients.{c_name}.enabled")
            validate_credentials(c_entry["credentials"], f"{label}.host_federations.clients.{c_name}.credentials")
            if "endpoint_ref" in c_entry:
                reference(c_entry["endpoint_ref"], f"{label}.host_federations.clients.{c_name}.endpoint_ref")
            if "gateway_slot" in c_entry:
                reference(c_entry["gateway_slot"], f"{label}.host_federations.clients.{c_name}.gateway_slot")
            if "config" in c_entry:
                if not isinstance(c_entry["config"], dict):
                    raise PlanError(f"{label}.host_federations.clients.{c_name}.config must be a mapping")
                check_no_plaintext_secrets(c_entry["config"], allow_vault_uri=False)
        if "description" in entry:
            if not isinstance(entry["description"], str):
                raise PlanError(f"{label}.host_federations.description must be a string")
            check_no_plaintext_secrets(entry["description"])
    return raw


def _validate_compiled_manifest(manifest: object, label: str) -> dict[str, Any]:
    if not isinstance(manifest, Mapping):
        raise PlanError(f"{label} must be a compiled manifest object")
    data = dict(manifest)
    if set(data.keys()) != _COMPILED_REQUIRED_KEYS:
        raise PlanError(f"{label} has missing or unsupported compiled-manifest fields")
    if (
        data["schema"] != COMPILED_SCHEMA
        or type(data["version"]) is not int
        or data["version"] != COMPILED_VERSION
        or data["api_version"] != MANIFEST_API_VERSION
    ):
        raise PlanError(f"{label} has unsupported compiled-manifest schema/version")
    supplied_digest = data["canonical_digest"]
    if not isinstance(supplied_digest, str) or len(supplied_digest) != 64:
        raise PlanError(f"{label} has invalid canonical_digest")
    without_digest = {k: v for k, v in data.items() if k != "canonical_digest"}
    expected_digest = digest(without_digest, output=True)
    if supplied_digest != expected_digest:
        raise PlanError(f"{label} canonical_digest does not match content")
    _validate_compiled_fleet(data["fleet"], label)
    machines = _validate_compiled_machines(data["machines"], label)
    services = _validate_compiled_services(data["service_deployments"], label)
    containers = _validate_compiled_containers(data["persistent_containers"], label)
    federations = _validate_compiled_federations(data["host_federations"], label)
    expected_capacity = validate_cross_resource_invariants(
        data["fleet"], machines, services, containers, federations
    )
    if data["capacity_summary"] != expected_capacity:
        raise PlanError(f"{label}.capacity_summary does not match re-derived capacity")
    expected_bindings = build_role_bindings(data["fleet"], services)
    if data["role_bindings"] != expected_bindings:
        raise PlanError(f"{label}.role_bindings does not match re-derived role bindings")
    return data


def _has_new_external_exposure(
    previous: Mapping[str, Any] | None,
    candidate: Mapping[str, Any],
) -> bool:
    cand_ext = candidate["external_exposure"]
    prev_ext = previous["external_exposure"] if previous is not None else None
    moved_machine = (
        previous is not None
        and previous["placement"]["machine"] != candidate["placement"]["machine"]
    )
    if cand_ext["enabled"] is True:
        if prev_ext is None or prev_ext["enabled"] is not True or moved_machine:
            return True
        if set(cand_ext["ports"]) - set(prev_ext["ports"]):
            return True
        if cand_ext["hostname"] is not None and cand_ext["hostname"] != prev_ext["hostname"]:
            return True
    cand_gw = candidate.get("gateway")
    prev_gw = previous.get("gateway") if previous is not None else None
    if cand_gw is not None:
        if prev_gw is None or moved_machine:
            return True
        if cand_gw["slot"] != prev_gw["slot"] or cand_gw["path_prefix"] != prev_gw["path_prefix"]:
            return True
        if cand_gw["external_exposure"] is True and prev_gw["external_exposure"] is not True:
            return True
    return False


def _has_new_credential_grant(
    previous_creds: Mapping[str, Any] | None,
    candidate_creds: Mapping[str, Any],
) -> bool:
    if not candidate_creds:
        return False
    if previous_creds is None:
        return True
    for key, value in candidate_creds.items():
        if key not in previous_creds:
            return True
        prev_val = previous_creds[key]
        if key == "scopes" and isinstance(value, list) and isinstance(prev_val, list):
            if set(value) - set(prev_val):
                return True
        elif key == "vaultRefs" and isinstance(value, Mapping) and isinstance(prev_val, Mapping):
            if any(rk not in prev_val or prev_val[rk] != rv for rk, rv in value.items()):
                return True
        elif prev_val != value:
            return True
    return False


def _has_new_secret_or_credential_grant(
    previous: Mapping[str, Any] | None,
    candidate: Mapping[str, Any],
) -> bool:
    cand_secrets = candidate["secrets"]
    prev_secrets = previous["secrets"] if previous is not None else None
    if cand_secrets:
        if prev_secrets is None:
            return True
        if any(k not in prev_secrets or prev_secrets[k] != v for k, v in cand_secrets.items()):
            return True
    prev_creds = previous["credentials"] if previous is not None else None
    return _has_new_credential_grant(prev_creds, candidate["credentials"])


def _volume_requests_deletion(volume: Mapping[str, Any]) -> bool:
    if volume.get("delete_on_remove") is True:
        return True
    return volume.get("retention_policy") != "preserve-on-delete"


def _volume_deletes_on_removal(volume: Mapping[str, Any]) -> bool:
    if volume.get("delete_on_remove") is True:
        return True
    return volume.get("retention_policy") == "delete-on-delete"


def _service_requests_volume_deletion(
    previous: Mapping[str, Any] | None,
    candidate: Mapping[str, Any],
) -> bool:
    storage = candidate["storage"]
    gen_policy = storage["generation_policy"]
    volumes = storage["volumes"]
    if gen_policy == "delete-on-delete":
        return True
    if gen_policy != "preserve-on-delete" and volumes:
        return True
    if any(_volume_requests_deletion(vol) for vol in volumes):
        return True
    if previous is not None:
        prev_vols = {vol["name"]: vol for vol in previous["storage"]["volumes"]}
        cand_vol_names = {vol["name"] for vol in volumes}
        for removed_name in set(prev_vols) - cand_vol_names:
            if _volume_deletes_on_removal(prev_vols[removed_name]):
                return True
    return False


def _container_requests_volume_deletion(
    previous: Mapping[str, Any] | None,
    candidate: Mapping[str, Any],
) -> bool:
    volumes = candidate["volumes"]
    if any(_volume_requests_deletion(vol) for vol in volumes):
        return True
    if previous is not None:
        prev_vols = {vol["name"]: vol for vol in previous["volumes"]}
        cand_vol_names = {vol["name"] for vol in volumes}
        for removed_name in set(prev_vols) - cand_vol_names:
            if _volume_deletes_on_removal(prev_vols[removed_name]):
                return True
    return False


def _classify_item(kind: str, name: str, action: str, reasons: set[str]) -> AdmissionItem:
    ordered = tuple(sorted(reasons))
    classification = "requires_explicit_approval" if ordered else "admitted_standing"
    return AdmissionItem(
        kind=kind,
        name=name,
        action=action,
        classification=classification,
        reasons=ordered,
    )


def _evaluate_fleet(
    prev_fleet: Mapping[str, Any] | None,
    cand_fleet: Mapping[str, Any],
) -> list[AdmissionItem]:
    cand_name = str(cand_fleet["name"])
    if prev_fleet is None:
        return [_classify_item("Fleet", cand_name, "added", {REASON_FLEET_CONTROL_PLANE_CHANGE})]
    if prev_fleet == cand_fleet:
        return []
    reasons: set[str] = set()
    if (
        prev_fleet["name"] != cand_fleet["name"]
        or prev_fleet["controller"] != cand_fleet["controller"]
        or prev_fleet["deployment_manager"] != cand_fleet["deployment_manager"]
    ):
        reasons.add(REASON_FLEET_CONTROL_PLANE_CHANGE)
    return [_classify_item("Fleet", cand_name, "modified", reasons)]


def _evaluate_machines(
    prev_machines: Mapping[str, dict[str, Any]],
    cand_machines: Mapping[str, dict[str, Any]],
) -> list[AdmissionItem]:
    items: list[AdmissionItem] = []
    for name in sorted(set(prev_machines) | set(cand_machines)):
        prev = prev_machines.get(name)
        cand = cand_machines.get(name)
        if prev is None and cand is not None:
            items.append(_classify_item("Machine", name, "added", {REASON_NEW_MACHINE_ENROLLMENT}))
        elif prev is not None and cand is None:
            items.append(_classify_item("Machine", name, "removed", set()))
        elif prev is not None and cand is not None and prev != cand:
            reasons: set[str] = set()
            if any(prev[field] != cand[field] for field in _MACHINE_IDENTITY_FIELDS):
                reasons.add(REASON_NEW_MACHINE_ENROLLMENT)
            items.append(_classify_item("Machine", name, "modified", reasons))
    return items


def _evaluate_service_deployments(
    prev_services: Mapping[str, dict[str, Any]],
    cand_services: Mapping[str, dict[str, Any]],
) -> list[AdmissionItem]:
    items: list[AdmissionItem] = []
    for name in sorted(set(prev_services) | set(cand_services)):
        prev = prev_services.get(name)
        cand = cand_services.get(name)
        if prev is None and cand is not None:
            reasons: set[str] = set()
            if not cand["builtin_template"]:
                reasons.add(REASON_UNAPPROVED_POLICY_CLASS)
            elif cand["image"] is not None:
                reasons.add(REASON_UNAPPROVED_IMAGE_OVERRIDE)
            if _has_new_external_exposure(None, cand):
                reasons.add(REASON_NEW_EXTERNAL_EXPOSURE)
            if _has_new_secret_or_credential_grant(None, cand):
                reasons.add(REASON_NEW_CREDENTIAL_GRANT)
            if _service_requests_volume_deletion(None, cand):
                reasons.add(REASON_VOLUME_DELETION_REQUESTED)
            items.append(_classify_item("ServiceDeployment", name, "added", reasons))
        elif prev is not None and cand is None:
            reasons = set()
            prev_storage = prev["storage"]
            prev_vols = prev_storage["volumes"]
            if prev_vols and (
                prev_storage["generation_policy"] == "delete-on-delete"
                or any(_volume_deletes_on_removal(vol) for vol in prev_vols)
            ):
                reasons.add(REASON_VOLUME_DELETION_REQUESTED)
            items.append(_classify_item("ServiceDeployment", name, "removed", reasons))
        elif prev is not None and cand is not None and prev != cand:
            reasons = set()
            if not cand["builtin_template"]:
                reasons.add(REASON_UNAPPROVED_POLICY_CLASS)
            elif cand["image"] is not None:
                reasons.add(REASON_UNAPPROVED_IMAGE_OVERRIDE)
            if _has_new_external_exposure(prev, cand):
                reasons.add(REASON_NEW_EXTERNAL_EXPOSURE)
            if _has_new_secret_or_credential_grant(prev, cand):
                reasons.add(REASON_NEW_CREDENTIAL_GRANT)
            if _service_requests_volume_deletion(prev, cand):
                reasons.add(REASON_VOLUME_DELETION_REQUESTED)
            items.append(_classify_item("ServiceDeployment", name, "modified", reasons))
    return items


def _evaluate_persistent_containers(
    prev_containers: Mapping[str, dict[str, Any]],
    cand_containers: Mapping[str, dict[str, Any]],
) -> list[AdmissionItem]:
    items: list[AdmissionItem] = []
    for name in sorted(set(prev_containers) | set(cand_containers)):
        prev = prev_containers.get(name)
        cand = cand_containers.get(name)
        if prev is None and cand is not None:
            reasons: set[str] = set()
            if cand["privileged"] is True:
                reasons.add(REASON_PRIVILEGED_CONTAINER)
            if cand["host_mounts"]:
                reasons.add(REASON_HOST_SENSITIVE_MOUNT)
            if _has_new_external_exposure(None, cand):
                reasons.add(REASON_NEW_EXTERNAL_EXPOSURE)
            if _has_new_secret_or_credential_grant(None, cand):
                reasons.add(REASON_NEW_CREDENTIAL_GRANT)
            if _container_requests_volume_deletion(None, cand):
                reasons.add(REASON_VOLUME_DELETION_REQUESTED)
            if (
                cand["policy_class"] != APPROVED_CONTAINER_POLICY_CLASS
                or not _IMMUTABLE_DIGEST_SUFFIX.search(cand["image"])
            ):
                reasons.add(REASON_UNAPPROVED_POLICY_CLASS)
            items.append(_classify_item("PersistentContainer", name, "added", reasons))
        elif prev is not None and cand is None:
            reasons = set()
            if any(_volume_deletes_on_removal(vol) for vol in prev["volumes"]):
                reasons.add(REASON_VOLUME_DELETION_REQUESTED)
            items.append(_classify_item("PersistentContainer", name, "removed", reasons))
        elif prev is not None and cand is not None and prev != cand:
            reasons = set()
            if cand["privileged"] is True:
                reasons.add(REASON_PRIVILEGED_CONTAINER)
            if cand["host_mounts"]:
                reasons.add(REASON_HOST_SENSITIVE_MOUNT)
            if _has_new_external_exposure(prev, cand):
                reasons.add(REASON_NEW_EXTERNAL_EXPOSURE)
            if _has_new_secret_or_credential_grant(prev, cand):
                reasons.add(REASON_NEW_CREDENTIAL_GRANT)
            if _container_requests_volume_deletion(prev, cand):
                reasons.add(REASON_VOLUME_DELETION_REQUESTED)
            if (
                cand["policy_class"] != APPROVED_CONTAINER_POLICY_CLASS
                or not _IMMUTABLE_DIGEST_SUFFIX.search(cand["image"])
            ):
                reasons.add(REASON_UNAPPROVED_POLICY_CLASS)
            items.append(_classify_item("PersistentContainer", name, "modified", reasons))
    return items


def _federation_expands_grants(
    previous: Mapping[str, Any] | None,
    candidate: Mapping[str, Any],
) -> bool:
    cand_sel = set(candidate["selector"]["machines"])
    prev_sel = set(previous["selector"]["machines"]) if previous is not None else set()
    if cand_sel - prev_sel:
        return True

    cand_vault = candidate["vault"]
    prev_vault = previous["vault"] if previous is not None else None
    cand_rr = cand_vault["relay_roles"]
    prev_rr = prev_vault["relay_roles"] if prev_vault is not None else {"roles": [], "machines": []}
    if set(cand_rr["roles"]) - set(prev_rr["roles"]):
        return True
    if set(cand_rr["machines"]) - set(prev_rr["machines"]):
        return True
    if prev_vault is not None and (
        cand_vault["runtime_profile"] != prev_vault["runtime_profile"]
        or cand_vault["scheduled_task"] != prev_vault["scheduled_task"]
    ):
        return True

    prev_clients = previous["clients"] if previous is not None else {}
    for client_name, client_spec in candidate["clients"].items():
        prev_client = prev_clients.get(client_name)
        cand_enabled = client_spec["enabled"] is True
        prev_enabled = prev_client is not None and prev_client["enabled"] is True
        if cand_enabled and not prev_enabled:
            return True
        prev_creds = prev_client["credentials"] if prev_client is not None else None
        if _has_new_credential_grant(prev_creds, client_spec["credentials"]):
            return True
        if cand_enabled and prev_client is not None:
            for routing_key in ("endpoint_ref", "gateway_slot"):
                if client_spec.get(routing_key) != prev_client.get(routing_key):
                    return True
    return False


def _evaluate_host_federations(
    prev_federations: Mapping[str, dict[str, Any]],
    cand_federations: Mapping[str, dict[str, Any]],
) -> list[AdmissionItem]:
    items: list[AdmissionItem] = []
    for name in sorted(set(prev_federations) | set(cand_federations)):
        prev = prev_federations.get(name)
        cand = cand_federations.get(name)
        if prev is None and cand is not None:
            reasons = {REASON_NEW_CREDENTIAL_GRANT} if _federation_expands_grants(None, cand) else set()
            items.append(_classify_item("HostFederation", name, "added", reasons))
        elif prev is not None and cand is None:
            items.append(_classify_item("HostFederation", name, "removed", set()))
        elif prev is not None and cand is not None and prev != cand:
            reasons = {REASON_NEW_CREDENTIAL_GRANT} if _federation_expands_grants(prev, cand) else set()
            items.append(_classify_item("HostFederation", name, "modified", reasons))
    return items


def evaluate_admission(
    previous: Mapping[str, object] | None,
    candidate: Mapping[str, object],
    *,
    source_revision: str,
    source_dirty: bool = False,
) -> AdmissionDecision:
    """Classify every resource delta against standing policy; fail closed on dirty/invalid revision."""
    boolean(source_dirty, "source_dirty")
    if source_dirty:
        raise PlanError("cannot evaluate admission from a dirty source revision")
    if not isinstance(source_revision, str) or not _HEX_REVISION.fullmatch(source_revision):
        raise PlanError("source_revision must be a valid hex commit revision")
    normalized_rev = source_revision.lower()

    cand = _validate_compiled_manifest(candidate, "candidate")
    prev = _validate_compiled_manifest(previous, "previous") if previous is not None else None

    all_items: list[AdmissionItem] = []
    all_items.extend(_evaluate_fleet(prev["fleet"] if prev else None, cand["fleet"]))
    all_items.extend(_evaluate_machines(prev["machines"] if prev else {}, cand["machines"]))
    all_items.extend(
        _evaluate_service_deployments(
            prev["service_deployments"] if prev else {},
            cand["service_deployments"],
        )
    )
    all_items.extend(
        _evaluate_persistent_containers(
            prev["persistent_containers"] if prev else {},
            cand["persistent_containers"],
        )
    )
    all_items.extend(
        _evaluate_host_federations(
            prev["host_federations"] if prev else {},
            cand["host_federations"],
        )
    )

    admitted = tuple(item for item in all_items if item.classification == "admitted_standing")
    approval = tuple(
        item for item in all_items if item.classification == "requires_explicit_approval"
    )
    reason_codes = tuple(sorted({code for item in approval for code in item.reasons}))
    status = "requires_explicit_approval" if approval else "admitted_standing"

    return AdmissionDecision(
        status=status,
        source_revision=normalized_rev,
        source_dirty=False,
        previous_digest=str(prev["canonical_digest"]) if prev is not None else None,
        candidate_digest=str(cand["canonical_digest"]),
        admitted_standing=admitted,
        requires_explicit_approval=approval,
        reason_codes=reason_codes,
    )


def validate_compiled_manifest(raw: Mapping[str, object], label: str = "manifest") -> dict[str, Any]:
    """Cryptographically validate a compiled fleet manifest object and its canonical_digest."""
    return _validate_compiled_manifest(raw, label)


def load_or_compile_manifest(raw: str | bytes) -> dict[str, Any]:
    """Accept either an already-compiled manifest JSON or a raw YAML/JSON fleet manifest."""
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    if not isinstance(raw_bytes, bytes) or len(raw_bytes) > MAX_BYTES:
        raise PlanError("manifest exceeds byte limit")
    stripped = raw_bytes.lstrip()
    if stripped.startswith(b"{"):
        try:
            parsed = decode(raw_bytes)
        except PlanError:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("schema") == COMPILED_SCHEMA:
            return _validate_compiled_manifest(parsed, "manifest")
    return compile_manifest(raw_bytes)
