"""Unit tests for standing-policy admission diffs and CLI admit-manifest."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.__main__ import main
from fleet_manager.admission_policy import (
    ADMISSION_SCHEMA,
    REASON_FLEET_CONTROL_PLANE_CHANGE,
    REASON_HOST_SENSITIVE_MOUNT,
    REASON_NEW_CREDENTIAL_GRANT,
    REASON_NEW_EXTERNAL_EXPOSURE,
    REASON_NEW_MACHINE_ENROLLMENT,
    REASON_PRIVILEGED_CONTAINER,
    REASON_UNAPPROVED_IMAGE_OVERRIDE,
    REASON_UNAPPROVED_POLICY_CLASS,
    REASON_VOLUME_DELETION_REQUESTED,
    evaluate_admission,
)
from fleet_manager.manifest_compiler import (
    MANIFEST_API_VERSION,
    compile_manifest_documents,
)
from fleet_manager.planning import PlanError, digest

VALID_REV = "0123456789abcdef0123456789abcdef01234567"
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def baseline_docs() -> list[dict[str, Any]]:
    return [
        {
            "apiVersion": MANIFEST_API_VERSION,
            "kind": "Fleet",
            "metadata": {"name": "example-fleet"},
            "spec": {
                "controller": "example-linux1",
                "releaseLock": "v2026.12.1",
                "deploymentManager": {
                    "provider": "komodo",
                    "substrateRef": "example-komodo-core",
                },
            },
        },
        {
            "apiVersion": MANIFEST_API_VERSION,
            "kind": "Machine",
            "metadata": {"name": "example-linux1"},
            "spec": {
                "substrate": "linux-bare-metal",
                "os": "linux",
                "containerRuntime": "podman-rootless-systemd",
                "roleClass": "non-interactive",
                "capacity": {"cpuMillis": 8000, "memoryMiB": 16384, "diskGiB": 200},
            },
        },
        {
            "apiVersion": MANIFEST_API_VERSION,
            "kind": "Machine",
            "metadata": {"name": "example-mdb2-wsl"},
            "spec": {
                "substrate": "wsl2",
                "os": "linux",
                "containerRuntime": "podman-wsl",
                "roleClass": "user-interactive",
                "periphery": {"requiresColdBootKeeper": True},
                "capacity": {"cpuMillis": 4000, "memoryMiB": 8192, "diskGiB": 100},
            },
        },
        {
            "apiVersion": MANIFEST_API_VERSION,
            "kind": "Machine",
            "metadata": {"name": "example-workstation"},
            "spec": {
                "substrate": "windows-host",
                "os": "windows",
                "containerRuntime": "none",
                "roleClass": "user-interactive",
                "capacity": {"cpuMillis": 2000, "memoryMiB": 4096, "diskGiB": 50},
            },
        },
    ]


def service_doc(
    name: str = "chat",
    *,
    service_ref: str = "services/chat",
    machine: str = "example-linux1",
    gateway: dict[str, Any] | None = None,
    external_exposure: bool | dict[str, Any] = False,
    secrets: dict[str, str] | None = None,
    credentials: dict[str, Any] | None = None,
    image: str | None = None,
    gen_policy: str = "preserve-on-delete",
    delete_on_remove: bool = False,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "role": name,
        "serviceRef": service_ref,
        "placement": {"machine": machine},
        "externalExposure": external_exposure,
        "storage": {
            "generationPolicy": gen_policy,
            "volumes": [
                {
                    "name": f"{name}-data",
                    "mountPath": f"/var/lib/{name}",
                    "deleteOnRemove": delete_on_remove,
                }
            ],
        },
        "resources": {
            "requests": {"cpuMillis": 500, "memoryMiB": 512, "diskGiB": 10},
            "limits": {"cpuMillis": 1000, "memoryMiB": 1024, "diskGiB": 20},
        },
    }
    if gateway is not None:
        spec["gateway"] = gateway
    if secrets is not None:
        spec["secrets"] = secrets
    if credentials is not None:
        spec["credentials"] = credentials
    if image is not None:
        spec["image"] = image
    return {
        "apiVersion": MANIFEST_API_VERSION,
        "kind": "ServiceDeployment",
        "metadata": {"name": name},
        "spec": spec,
    }


def container_doc(
    name: str = "example-worker",
    *,
    machine: str = "example-mdb2-wsl",
    policy_class: str = "unprivileged-approved",
    privileged: bool = False,
    host_mounts: list[Any] | None = None,
    external_exposure: bool | dict[str, Any] = False,
    secrets: dict[str, str] | None = None,
    credentials: dict[str, Any] | None = None,
    retention_policy: str = "preserve-on-delete",
    delete_on_remove: bool = False,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "placement": {"machine": machine},
        "image": f"ghcr.io/example-user/example-worker:1.0@{DIGEST_A}",
        "policyClass": policy_class,
        "privileged": privileged,
        "externalExposure": external_exposure,
        "volumes": [
            {
                "name": f"{name}-vol",
                "mountPath": "/data",
                "retentionPolicy": retention_policy,
                "deleteOnRemove": delete_on_remove,
            }
        ],
        "resources": {
            "requests": {"cpuMillis": 500, "memoryMiB": 512, "diskGiB": 10},
            "limits": {"cpuMillis": 1000, "memoryMiB": 1024, "diskGiB": 20},
        },
    }
    if host_mounts is not None:
        spec["hostMounts"] = host_mounts
    if secrets is not None:
        spec["secrets"] = secrets
    if credentials is not None:
        spec["credentials"] = credentials
    return {
        "apiVersion": MANIFEST_API_VERSION,
        "kind": "PersistentContainer",
        "metadata": {"name": name},
        "spec": spec,
    }


def federation_doc(
    name: str = "workstation-federation",
    *,
    machines: list[str] | None = None,
    runtime_profile: str = "windows-user-vault",
    scheduled_task: bool | str = True,
    relay_roles: list[str] | dict[str, Any] | None = None,
    dispatch_enabled: bool = True,
    chat_enabled: bool = True,
    client_credentials: dict[str, Any] | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    dispatch_client: dict[str, Any] = {"enabled": dispatch_enabled}
    if client_credentials is not None:
        dispatch_client["credentials"] = client_credentials
    spec: dict[str, Any] = {
        "selector": {"machines": list(machines or ["example-workstation"])},
        "vault": {
            "runtimeProfile": runtime_profile,
            "scheduledTask": scheduled_task,
            "relayRoles": relay_roles if relay_roles is not None else [],
        },
        "clients": {
            "dispatch": dispatch_client,
            "chat": chat_enabled,
        },
    }
    if description is not None:
        spec["description"] = description
    return {
        "apiVersion": MANIFEST_API_VERSION,
        "kind": "HostFederation",
        "metadata": {"name": name},
        "spec": spec,
    }


def _rehash_compiled(compiled: dict[str, Any]) -> dict[str, Any]:
    copy_doc = copy.deepcopy(compiled)
    without = {k: v for k, v in copy_doc.items() if k != "canonical_digest"}
    copy_doc["canonical_digest"] = digest(without, output=True)
    return copy_doc


def test_dirty_tree_or_invalid_source_revision_is_refused() -> None:
    compiled = compile_manifest_documents(baseline_docs())

    with pytest.raises(PlanError, match="dirty"):
        evaluate_admission(compiled, compiled, source_revision=VALID_REV, source_dirty=True)

    for bad_rev in ("", "abc", "not-a-hex-sha!", "g" * 40, "123456"):
        with pytest.raises(PlanError, match="source_revision"):
            evaluate_admission(compiled, compiled, source_revision=bad_rev, source_dirty=False)


def test_tampered_digest_and_malformed_precompiled_types_are_refused() -> None:
    compiled = compile_manifest_documents([*baseline_docs(), container_doc("example-worker")])

    # Wrong digest refused
    tampered = copy.deepcopy(compiled)
    tampered["canonical_digest"] = "0" * 64
    with pytest.raises(PlanError, match="canonical_digest"):
        evaluate_admission(None, tampered, source_revision=VALID_REV)

    # Crafted pre-compiled manifest with valid recomputed digest but privileged: 1 (int, not bool)
    bad_priv = copy.deepcopy(compiled)
    bad_priv["persistent_containers"]["example-worker"]["privileged"] = 1
    bad_priv = _rehash_compiled(bad_priv)
    with pytest.raises(PlanError, match="boolean"):
        evaluate_admission(None, bad_priv, source_revision=VALID_REV)

    # Crafted external_exposure.enabled: 1 (int, not bool)
    bad_ext = copy.deepcopy(compiled)
    bad_ext["persistent_containers"]["example-worker"]["external_exposure"]["enabled"] = 1
    bad_ext = _rehash_compiled(bad_ext)
    with pytest.raises(PlanError, match="boolean"):
        evaluate_admission(None, bad_ext, source_revision=VALID_REV)

    # Crafted freeform credentials injected into pre-compiled manifest
    bad_cred = copy.deepcopy(compiled)
    bad_cred["persistent_containers"]["example-worker"]["credentials"] = {"raw": "secret"}
    bad_cred = _rehash_compiled(bad_cred)
    with pytest.raises(PlanError, match="unsupported fields"):
        evaluate_admission(None, bad_cred, source_revision=VALID_REV)

    # Crafted pre-compiled manifest spoofing builtin_template/template_id on a custom service
    compiled_custom = compile_manifest_documents([
        *baseline_docs(),
        service_doc("custom-svc", service_ref="services/custom-thirdparty"),
    ])
    spoofed_tpl = copy.deepcopy(compiled_custom)
    spoofed_tpl["service_deployments"]["custom-svc"]["builtin_template"] = True
    spoofed_tpl["service_deployments"]["custom-svc"]["template_id"] = "chat.service"
    spoofed_tpl = _rehash_compiled(spoofed_tpl)
    with pytest.raises(PlanError, match="template provenance mismatch"):
        evaluate_admission(None, spoofed_tpl, source_revision=VALID_REV)

    # Crafted pre-compiled manifest with spoofed role_bindings
    compiled_svc = compile_manifest_documents([*baseline_docs(), service_doc("chat")])
    spoofed_rb = copy.deepcopy(compiled_svc)
    spoofed_rb["role_bindings"]["bindings"]["chat"]["resource"] = "spoofed-stack"
    spoofed_rb = _rehash_compiled(spoofed_rb)
    with pytest.raises(PlanError, match="re-derived role bindings"):
        evaluate_admission(None, spoofed_rb, source_revision=VALID_REV)

    # Crafted pre-compiled manifest with spoofed capacity_summary
    spoofed_cap = copy.deepcopy(compiled_svc)
    spoofed_cap["capacity_summary"]["example-linux1"]["requested"]["cpuMillis"] = 0
    spoofed_cap = _rehash_compiled(spoofed_cap)
    with pytest.raises(PlanError, match="re-derived capacity"):
        evaluate_admission(None, spoofed_cap, source_revision=VALID_REV)

    # Crafted pre-compiled manifest bypassing podman-wsl requiresColdBootKeeper
    bad_wsl = copy.deepcopy(compiled)
    bad_wsl["machines"]["example-mdb2-wsl"]["periphery"]["requires_cold_boot_keeper"] = False
    bad_wsl = _rehash_compiled(bad_wsl)
    with pytest.raises(PlanError, match="requiresColdBootKeeper"):
        evaluate_admission(None, bad_wsl, source_revision=VALID_REV)

    # Crafted pre-compiled manifest smuggling opaque secret key or vault:// ref in config
    bad_secret_cfg = copy.deepcopy(compiled_svc)
    bad_secret_cfg["service_deployments"]["chat"]["config"]["apiToken"] = "opaque-private-value"
    bad_secret_cfg = _rehash_compiled(bad_secret_cfg)
    with pytest.raises(PlanError, match="secret fields are prohibited in config"):
        evaluate_admission(None, bad_secret_cfg, source_revision=VALID_REV)

    bad_vault_cfg = copy.deepcopy(compiled_svc)
    bad_vault_cfg["service_deployments"]["chat"]["config"]["normalKey"] = "vault://example-fleet/smuggled"
    bad_vault_cfg = _rehash_compiled(bad_vault_cfg)
    with pytest.raises(PlanError, match="vault:// secret references are prohibited in config"):
        evaluate_admission(None, bad_vault_cfg, source_revision=VALID_REV)


def test_standing_policy_admits_clean_builtin_service_and_approved_container() -> None:
    previous = compile_manifest_documents(baseline_docs())
    candidate = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat"),
        container_doc("example-worker"),
    ])

    decision = evaluate_admission(previous, candidate, source_revision=VALID_REV.upper())
    assert decision.status == "admitted_standing"
    assert decision.standing_admitted is True
    assert decision.source_revision == VALID_REV.lower()
    assert decision.requires_explicit_approval == ()
    assert decision.reason_codes == ()
    assert {(item.kind, item.name, item.action) for item in decision.admitted_standing} == {
        ("ServiceDeployment", "chat", "added"),
        ("PersistentContainer", "example-worker", "added"),
    }

    exported = decision.as_dict()
    assert exported["schema"] == ADMISSION_SCHEMA
    assert exported["mutations_performed"] is False


def test_removing_workload_with_preserve_on_delete_is_standing_admitted() -> None:
    previous = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat"),
        container_doc("example-worker"),
    ])
    candidate = compile_manifest_documents(baseline_docs())

    decision = evaluate_admission(previous, candidate, source_revision=VALID_REV)
    assert decision.status == "admitted_standing"
    assert {(item.kind, item.name, item.action) for item in decision.admitted_standing} == {
        ("ServiceDeployment", "chat", "removed"),
        ("PersistentContainer", "example-worker", "removed"),
    }


def test_privileged_host_mount_unapproved_class_and_image_override_require_approval() -> None:
    previous = compile_manifest_documents(baseline_docs())
    candidate = compile_manifest_documents([
        *baseline_docs(),
        container_doc(
            "risky-box",
            privileged=True,
            host_mounts=[{"hostPath": "/var/run/podman", "mountPath": "/run/podman", "readOnly": True}],
            policy_class="elevated-ops",
        ),
        service_doc("custom-svc", service_ref="services/custom-thirdparty"),
        service_doc(
            "chat",
            service_ref="services/chat",
            image=f"ghcr.io/example-user/custom-chat:2.0@{DIGEST_B}",
        ),
    ])

    decision = evaluate_admission(previous, candidate, source_revision=VALID_REV)
    assert decision.status == "requires_explicit_approval"
    assert decision.standing_admitted is False
    by_name = {item.name: item for item in decision.requires_explicit_approval}
    assert by_name["risky-box"].reasons == (
        REASON_HOST_SENSITIVE_MOUNT,
        REASON_PRIVILEGED_CONTAINER,
        REASON_UNAPPROVED_POLICY_CLASS,
    )
    assert by_name["custom-svc"].reasons == (REASON_UNAPPROVED_POLICY_CLASS,)
    assert by_name["chat"].reasons == (REASON_UNAPPROVED_IMAGE_OVERRIDE,)


def test_exact_exposed_endpoints_diff_ports_hostnames_and_gateway_routes() -> None:
    gw_v1 = {"slot": "chat-route", "pathPrefix": "/chat", "externalExposure": True}
    ext_v1 = {"enabled": True, "ports": [443], "hostname": "chat-a.example"}
    prev = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", gateway=gw_v1, external_exposure=ext_v1),
    ])

    # Unchanged exposure with config-only tweak stays admitted_standing
    tuned_docs = [*baseline_docs(), service_doc("chat", gateway=gw_v1, external_exposure=ext_v1)]
    tuned_docs[-1]["spec"]["config"] = {"logLevel": "debug"}
    d_same = evaluate_admission(prev, compile_manifest_documents(tuned_docs), source_revision=VALID_REV)
    assert d_same.status == "admitted_standing"

    # Adding an external port triggers new_external_exposure
    ext_new_port = {"enabled": True, "ports": [443, 8443], "hostname": "chat-a.example"}
    cand_port = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", gateway=gw_v1, external_exposure=ext_new_port),
    ])
    d_port = evaluate_admission(prev, cand_port, source_revision=VALID_REV)
    assert d_port.reason_codes == (REASON_NEW_EXTERNAL_EXPOSURE,)

    # Changing hostname triggers new_external_exposure
    ext_new_host = {"enabled": True, "ports": [443], "hostname": "chat-b.example"}
    cand_host = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", gateway=gw_v1, external_exposure=ext_new_host),
    ])
    d_host = evaluate_admission(prev, cand_host, source_revision=VALID_REV)
    assert d_host.reason_codes == (REASON_NEW_EXTERNAL_EXPOSURE,)

    # Changing Gateway pathPrefix triggers new_external_exposure
    gw_new_path = {"slot": "chat-route", "pathPrefix": "/chat-v2", "externalExposure": True}
    cand_path = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", gateway=gw_new_path, external_exposure=ext_v1),
    ])
    d_path = evaluate_admission(prev, cand_path, source_revision=VALID_REV)
    assert d_path.reason_codes == (REASON_NEW_EXTERNAL_EXPOSURE,)

    # Changing Gateway slot triggers new_external_exposure
    gw_new_slot = {"slot": "chat-route-alt", "pathPrefix": "/chat", "externalExposure": True}
    cand_slot = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", gateway=gw_new_slot, external_exposure=ext_v1),
    ])
    d_slot = evaluate_admission(prev, cand_slot, source_revision=VALID_REV)
    assert d_slot.reason_codes == (REASON_NEW_EXTERNAL_EXPOSURE,)

    # Moving an externally exposed PersistentContainer to a different machine triggers new_external_exposure
    prev_box = compile_manifest_documents([
        *baseline_docs(),
        container_doc("edge-proxy", machine="example-linux1", external_exposure=ext_v1),
    ])
    cand_box_moved = compile_manifest_documents([
        *baseline_docs(),
        container_doc("edge-proxy", machine="example-mdb2-wsl", external_exposure=ext_v1),
    ])
    d_moved_box = evaluate_admission(prev_box, cand_box_moved, source_revision=VALID_REV)
    assert d_moved_box.reason_codes == (REASON_NEW_EXTERNAL_EXPOSURE,)

    # Moving an externally exposed ServiceDeployment to a different machine triggers new_external_exposure
    cand_svc_moved = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", machine="example-mdb2-wsl", gateway=gw_v1, external_exposure=ext_v1),
    ])
    d_moved_svc = evaluate_admission(prev, cand_svc_moved, source_revision=VALID_REV)
    assert d_moved_svc.reason_codes == (REASON_NEW_EXTERNAL_EXPOSURE,)

    # Moving an UNEXPOSED container between enrolled machines stays admitted_standing
    prev_unexposed = compile_manifest_documents([
        *baseline_docs(),
        container_doc("internal-worker", machine="example-linux1", external_exposure=False),
    ])
    cand_unexposed_moved = compile_manifest_documents([
        *baseline_docs(),
        container_doc("internal-worker", machine="example-mdb2-wsl", external_exposure=False),
    ])
    assert evaluate_admission(
        prev_unexposed, cand_unexposed_moved, source_revision=VALID_REV
    ).status == "admitted_standing"


def test_secrets_and_credentials_deltas_both_trigger_new_credential_grant() -> None:
    prev = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", secrets={"identity": "vault://example-fleet/chat/id-v1"}),
        container_doc("example-worker", secrets={"cacheKey": "vault://example-fleet/worker/k1"}),
    ])

    # Modifying an existing vault:// secret URI on ServiceDeployment -> new_credential_grant
    cand_rot_secret = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", secrets={"identity": "vault://example-fleet/chat/id-v2"}),
        container_doc("example-worker", secrets={"cacheKey": "vault://example-fleet/worker/k1"}),
    ])
    d1 = evaluate_admission(prev, cand_rot_secret, source_revision=VALID_REV)
    assert d1.reason_codes == (REASON_NEW_CREDENTIAL_GRANT,)

    # Adding a new secret key on PersistentContainer -> new_credential_grant
    cand_add_secret = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", secrets={"identity": "vault://example-fleet/chat/id-v1"}),
        container_doc(
            "example-worker",
            secrets={
                "cacheKey": "vault://example-fleet/worker/k1",
                "extraKey": "vault://example-fleet/worker/k2",
            },
        ),
    ])
    d2 = evaluate_admission(prev, cand_add_secret, source_revision=VALID_REV)
    assert d2.reason_codes == (REASON_NEW_CREDENTIAL_GRANT,)

    # Adding strict credentials binding on ServiceDeployment -> new_credential_grant
    cand_cred = compile_manifest_documents([
        *baseline_docs(),
        service_doc(
            "chat",
            secrets={"identity": "vault://example-fleet/chat/id-v1"},
            credentials={"gatewayVaultBinding": "chat-vault-binding"},
        ),
        container_doc("example-worker", secrets={"cacheKey": "vault://example-fleet/worker/k1"}),
    ])
    d3 = evaluate_admission(prev, cand_cred, source_revision=VALID_REV)
    assert d3.reason_codes == (REASON_NEW_CREDENTIAL_GRANT,)

    # Config-only update keeping secrets/credentials unchanged stays admitted_standing
    cand_cfg_docs = [
        *baseline_docs(),
        service_doc("chat", secrets={"identity": "vault://example-fleet/chat/id-v1"}),
        container_doc("example-worker", secrets={"cacheKey": "vault://example-fleet/worker/k1"}),
    ]
    cand_cfg_docs[-2]["spec"]["config"] = {"logLevel": "warn"}
    d4 = evaluate_admission(prev, compile_manifest_documents(cand_cfg_docs), source_revision=VALID_REV)
    assert d4.status == "admitted_standing"


def test_host_federation_expansion_triggers_new_credential_grant_and_shrinking_is_admitted() -> None:
    prev = compile_manifest_documents([
        *baseline_docs(),
        federation_doc(
            machines=["example-workstation"],
            relay_roles={"roles": ["dispatch"], "machines": ["example-linux1"]},
            dispatch_enabled=True,
            chat_enabled=False,
        ),
    ])

    # 1. Selector machine expansion
    cand_sel = compile_manifest_documents([
        *baseline_docs(),
        federation_doc(
            machines=["example-workstation", "example-mdb2-wsl"],
            relay_roles={"roles": ["dispatch"], "machines": ["example-linux1"]},
            dispatch_enabled=True,
            chat_enabled=False,
        ),
    ])
    assert evaluate_admission(prev, cand_sel, source_revision=VALID_REV).reason_codes == (
        REASON_NEW_CREDENTIAL_GRANT,
    )

    # 2. Relay host expansion in vault.relayRoles.machines
    cand_relay_host = compile_manifest_documents([
        *baseline_docs(),
        federation_doc(
            machines=["example-workstation"],
            relay_roles={"roles": ["dispatch"], "machines": ["example-linux1", "example-mdb2-wsl"]},
            dispatch_enabled=True,
            chat_enabled=False,
        ),
    ])
    assert evaluate_admission(prev, cand_relay_host, source_revision=VALID_REV).reason_codes == (
        REASON_NEW_CREDENTIAL_GRANT,
    )

    # 3. Changing vault.runtimeProfile
    cand_profile = compile_manifest_documents([
        *baseline_docs(),
        federation_doc(
            machines=["example-workstation"],
            runtime_profile="podman-relay-v2",
            relay_roles={"roles": ["dispatch"], "machines": ["example-linux1"]},
            dispatch_enabled=True,
            chat_enabled=False,
        ),
    ])
    assert evaluate_admission(prev, cand_profile, source_revision=VALID_REV).reason_codes == (
        REASON_NEW_CREDENTIAL_GRANT,
    )

    # 4. Changing vault.scheduledTask
    cand_task = compile_manifest_documents([
        *baseline_docs(),
        federation_doc(
            machines=["example-workstation"],
            scheduled_task="custom-relay-task",
            relay_roles={"roles": ["dispatch"], "machines": ["example-linux1"]},
            dispatch_enabled=True,
            chat_enabled=False,
        ),
    ])
    assert evaluate_admission(prev, cand_task, source_revision=VALID_REV).reason_codes == (
        REASON_NEW_CREDENTIAL_GRANT,
    )

    # 5. Enabling a previously disabled client (chat: false -> true)
    cand_enable_client = compile_manifest_documents([
        *baseline_docs(),
        federation_doc(
            machines=["example-workstation"],
            relay_roles={"roles": ["dispatch"], "machines": ["example-linux1"]},
            dispatch_enabled=True,
            chat_enabled=True,
        ),
    ])
    assert evaluate_admission(prev, cand_enable_client, source_revision=VALID_REV).reason_codes == (
        REASON_NEW_CREDENTIAL_GRANT,
    )

    # 6. Disabling a client and updating description alone -> admitted_standing
    cand_shrink = compile_manifest_documents([
        *baseline_docs(),
        federation_doc(
            machines=["example-workstation"],
            relay_roles={"roles": ["dispatch"], "machines": ["example-linux1"]},
            dispatch_enabled=False,
            chat_enabled=False,
            description="reduced scope",
        ),
    ])
    d_shrink = evaluate_admission(prev, cand_shrink, source_revision=VALID_REV)
    assert d_shrink.status == "admitted_standing"


def test_fleet_control_plane_changes_require_approval_while_release_lock_is_explicitly_admitted() -> None:
    prev = compile_manifest_documents(baseline_docs())

    # releaseLock bump alone is explicitly classified as admitted_standing
    docs_lock = baseline_docs()
    docs_lock[0]["spec"]["releaseLock"] = "v2026.12.2"
    d_lock = evaluate_admission(prev, compile_manifest_documents(docs_lock), source_revision=VALID_REV)
    assert d_lock.status == "admitted_standing"
    assert any(
        item.kind == "Fleet" and item.name == "example-fleet" and item.action == "modified"
        for item in d_lock.admitted_standing
    )

    # controller change requires explicit approval
    docs_ctrl = baseline_docs()
    docs_ctrl[0]["spec"]["controller"] = "example-mdb2-wsl"
    d_ctrl = evaluate_admission(prev, compile_manifest_documents(docs_ctrl), source_revision=VALID_REV)
    assert d_ctrl.status == "requires_explicit_approval"
    assert d_ctrl.reason_codes == (REASON_FLEET_CONTROL_PLANE_CHANGE,)

    # deploymentManager change requires explicit approval
    docs_dm = baseline_docs()
    docs_dm[0]["spec"]["deploymentManager"]["substrateRef"] = "other-komodo-core"
    d_dm = evaluate_admission(prev, compile_manifest_documents(docs_dm), source_revision=VALID_REV)
    assert d_dm.status == "requires_explicit_approval"
    assert d_dm.reason_codes == (REASON_FLEET_CONTROL_PLANE_CHANGE,)


@pytest.mark.parametrize(
    "field,new_value",
    [
        ("substrate", "cloud-vm"),
        ("physicalHost", "example-host-new"),
        ("os", "freebsd"),
        ("roleClass", "user-interactive"),
        ("containerRuntime", "podman-wsl"),
    ],
)
def test_machine_identity_bearing_changes_trigger_new_machine_enrollment(
    field: str,
    new_value: str,
) -> None:
    prev = compile_manifest_documents(baseline_docs())
    docs = baseline_docs()
    linux1 = next(d for d in docs if d["kind"] == "Machine" and d["metadata"]["name"] == "example-linux1")
    linux1["spec"][field] = new_value
    decision = evaluate_admission(prev, compile_manifest_documents(docs), source_revision=VALID_REV)
    assert decision.status == "requires_explicit_approval"
    assert decision.reason_codes == (REASON_NEW_MACHINE_ENROLLMENT,)


def test_machine_capacity_only_update_is_standing_admitted() -> None:
    prev = compile_manifest_documents(baseline_docs())
    docs = baseline_docs()
    linux1 = next(d for d in docs if d["kind"] == "Machine" and d["metadata"]["name"] == "example-linux1")
    linux1["spec"]["capacity"]["memoryMiB"] = 32768
    decision = evaluate_admission(prev, compile_manifest_documents(docs), source_revision=VALID_REV)
    assert decision.status == "admitted_standing"
    assert any(
        item.kind == "Machine" and item.name == "example-linux1" and item.action == "modified"
        for item in decision.admitted_standing
    )


def test_volume_deletion_requested_on_add_modify_and_remove() -> None:
    prev = compile_manifest_documents(baseline_docs())
    cand_delete_policy = compile_manifest_documents([
        *baseline_docs(),
        service_doc("chat", gen_policy="delete-on-delete"),
        container_doc("example-worker", retention_policy="delete-on-delete"),
    ])
    decision = evaluate_admission(prev, cand_delete_policy, source_revision=VALID_REV)
    assert decision.status == "requires_explicit_approval"
    assert decision.reason_codes == (REASON_VOLUME_DELETION_REQUESTED,)
    assert len(decision.requires_explicit_approval) == 2

    # Removing a deployment whose volume policy is delete-on-delete also requires explicit approval
    decision_remove = evaluate_admission(cand_delete_policy, prev, source_revision=VALID_REV)
    assert decision_remove.status == "requires_explicit_approval"
    assert decision_remove.reason_codes == (REASON_VOLUME_DELETION_REQUESTED,)


def test_initial_enrollment_without_previous_flags_fleet_and_machines() -> None:
    cand_initial = compile_manifest_documents([*baseline_docs(), service_doc("chat")])
    decision_initial = evaluate_admission(None, cand_initial, source_revision=VALID_REV)
    assert decision_initial.status == "requires_explicit_approval"
    assert set(decision_initial.reason_codes) == {
        REASON_FLEET_CONTROL_PLANE_CHANGE,
        REASON_NEW_MACHINE_ENROLLMENT,
    }
    assert any(
        item.kind == "ServiceDeployment" and item.name == "chat"
        for item in decision_initial.admitted_standing
    )


def test_cli_admit_manifest_exit_codes_and_zero_host_mutations(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prev_path = tmp_path / "previous.json"
    cand_ok_path = tmp_path / "candidate-ok.json"
    cand_approval_path = tmp_path / "candidate-approval.json"

    prev_compiled = compile_manifest_documents(baseline_docs())
    prev_path.write_text(json.dumps(prev_compiled), encoding="utf-8")
    cand_ok_path.write_text(json.dumps([*baseline_docs(), service_doc("chat")]), encoding="utf-8")
    cand_approval_path.write_text(
        json.dumps([*baseline_docs(), container_doc("priv", privileged=True)]),
        encoding="utf-8",
    )
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    # Standing-admitted delta -> exit 0
    rc = main([
        "admit-manifest",
        "--previous", str(prev_path),
        "--candidate", str(cand_ok_path),
        "--source-revision", VALID_REV,
    ])
    assert rc == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["status"] == "admitted_standing"
    assert out_ok["mutations_performed"] is False

    # Requires explicit approval -> exit 2
    rc = main([
        "admit-manifest",
        "--previous", str(prev_path),
        "--candidate", str(cand_approval_path),
        "--source-revision", VALID_REV,
    ])
    assert rc == 2
    out_approval = json.loads(capsys.readouterr().out)
    assert out_approval["status"] == "requires_explicit_approval"
    assert REASON_PRIVILEGED_CONTAINER in out_approval["reason_codes"]

    # Dirty tree -> exit 1
    rc = main([
        "admit-manifest",
        "--candidate", str(cand_ok_path),
        "--source-revision", VALID_REV,
        "--dirty",
    ])
    assert rc == 1
    assert "dirty" in capsys.readouterr().err.lower()

    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}
