"""Unit tests for built-in service templates and the declarative fleet manifest compiler."""

from __future__ import annotations

import copy
import importlib
import json
from pathlib import Path
from typing import Any

import pytest
from fleet_manager.__main__ import main
from fleet_manager.loadout_templates import (
    BUILTIN_SERVICE_TEMPLATE_IDS,
    SERVICE_REF_TO_TEMPLATE_ID,
    actions_arc_template,
    builtin_service_templates,
    builtin_templates,
    chat_service_template,
    service_template_for_ref,
)
from fleet_manager.manifest_compiler import (
    COMPILED_SCHEMA,
    MANIFEST_API_VERSION,
    compile_manifest,
    compile_manifest_documents,
    parse_manifest_documents,
)
from fleet_manager.planning import PlanError, canonical
from fleet_manager.role_bindings import parse_bindings

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def sample_yaml() -> str:
    return f"""
apiVersion: {MANIFEST_API_VERSION}
kind: Fleet
metadata:
  name: example-fleet
  labels:
    env: staging
spec:
  controller: example-linux1
  releaseLock: v2026.12.1
  deploymentManager:
    provider: komodo
    substrateRef: example-komodo-core
---
apiVersion: {MANIFEST_API_VERSION}
kind: Machine
metadata:
  name: example-linux1
spec:
  substrate: linux-bare-metal
  os: linux
  containerRuntime: podman-rootless-systemd
  roleClass: non-interactive
  periphery:
    systemdLinger: true
    managedBy: systemd
  capacity:
    cpuMillis: 8000
    memoryMiB: 16384
    diskGiB: 200
---
apiVersion: {MANIFEST_API_VERSION}
kind: Machine
metadata:
  name: example-mdb2-wsl
spec:
  substrate: wsl2
  os: linux
  containerRuntime: podman-wsl
  roleClass: user-interactive
  physicalHost: example-mdb2
  periphery:
    requiresColdBootKeeper: true
    wslDistro: ubuntu-example
  capacity:
    cpuMillis: 4000
    memoryMiB: 8192
    diskGiB: 100
---
apiVersion: {MANIFEST_API_VERSION}
kind: Machine
metadata:
  name: example-workstation
spec:
  substrate: windows-host
  os: windows
  containerRuntime: none
  roleClass: user-interactive
  capacity:
    cpuMillis: 2000
    memoryMiB: 4096
    diskGiB: 50
---
apiVersion: {MANIFEST_API_VERSION}
kind: ServiceDeployment
metadata:
  name: gateway
spec:
  role: gateway
  serviceRef: services/gateway
  placement:
    machine: example-linux1
  gateway:
    slot: ingress-root
    pathPrefix: /gateway
  storage:
    generationPolicy: preserve-on-delete
    volumes:
      - name: gateway-state
        mountPath: /var/lib/gateway
        sizeGiB: 5
  secrets:
    tlsKey: vault://example-fleet/gateway/tls-key
  config:
    logLevel: info
  resources:
    requests:
      cpuMillis: 1000
      memoryMiB: 1024
      diskGiB: 10
    limits:
      cpuMillis: 2000
      memoryMiB: 2048
      diskGiB: 20
---
apiVersion: {MANIFEST_API_VERSION}
kind: ServiceDeployment
metadata:
  name: chat
spec:
  role: chat
  serviceRef: services/chat
  placement:
    machine: example-linux1
  dependsOn:
    - gateway
  gateway:
    slot: chat-route
    pathPrefix: /chat
  storage:
    generationPolicy: preserve-on-delete
    volumes:
      - name: chat-data
        mountPath: /var/lib/chat
  secrets:
    domainIdentity: vault://example-fleet/chat/identity
  resources:
    requests:
      cpuMillis: 1000
      memoryMiB: 2048
      diskGiB: 20
    limits:
      cpuMillis: 2000
      memoryMiB: 4096
      diskGiB: 40
---
apiVersion: {MANIFEST_API_VERSION}
kind: PersistentContainer
metadata:
  name: example-cache
spec:
  placement:
    machine: example-mdb2-wsl
  image: ghcr.io/example-user/example-cache:1.0@{DIGEST_A}
  policyClass: unprivileged-approved
  volumes:
    - name: cache-data
      mountPath: /data
      retentionPolicy: preserve-on-delete
  resources:
    requests:
      cpuMillis: 500
      memoryMiB: 512
      diskGiB: 10
    limits:
      cpuMillis: 1000
      memoryMiB: 1024
      diskGiB: 20
---
apiVersion: {MANIFEST_API_VERSION}
kind: HostFederation
metadata:
  name: workstation-federation
spec:
  selector:
    machines:
      - example-workstation
      - example-mdb2-wsl
  vault:
    runtimeProfile: windows-user-vault
    scheduledTask: example-vault-relay
    relayRoles:
      - pull-requests
      - dispatch
  clients:
    pull-requests: true
    dispatch:
      enabled: true
      gatewaySlot: dispatch-route
    index: false
    chat: true
"""


def sample_documents() -> list[dict[str, Any]]:
    return parse_manifest_documents(sample_yaml())


def test_builtin_service_templates_preserve_arc_and_match_chat_catalog() -> None:
    arc = actions_arc_template()
    assert arc["id"] == "actions.arc"
    assert arc["provides"] == ["actions.runner"]

    all_ids = {tpl["id"] for tpl in builtin_templates()}
    expected_services = {
        "gateway.service",
        "dispatch.service",
        "pull-requests.service",
        "index.service",
        "chat.service",
        "ssh.service",
    }
    assert BUILTIN_SERVICE_TEMPLATE_IDS == expected_services
    assert all_ids == {"actions.arc", *expected_services}
    assert len(builtin_service_templates()) == 6

    assert SERVICE_REF_TO_TEMPLATE_ID["services/pr"] == "pull-requests.service"
    assert SERVICE_REF_TO_TEMPLATE_ID["services/pull-requests"] == "pull-requests.service"
    pr_tpl = service_template_for_ref("services/pr")
    assert pr_tpl is not None and pr_tpl["id"] == "pull-requests.service"

    repo_root = Path(__file__).resolve().parents[2]
    chat_catalog_path = repo_root / "services" / "chat" / "container" / "loadout-catalog.json"
    chat_catalog = json.loads(chat_catalog_path.read_text(encoding="utf-8"))
    assert canonical(chat_service_template()) == canonical(chat_catalog["templates"][0])


def test_compile_valid_multi_document_yaml_is_deterministic_and_emits_valid_role_bindings() -> None:
    compiled = compile_manifest(sample_yaml())
    assert compiled["schema"] == COMPILED_SCHEMA
    assert compiled["version"] == 1
    assert compiled["api_version"] == MANIFEST_API_VERSION
    assert compiled["fleet"]["name"] == "example-fleet"
    assert set(compiled["machines"]) == {
        "example-linux1",
        "example-mdb2-wsl",
        "example-workstation",
    }
    assert set(compiled["service_deployments"]) == {"gateway", "chat"}
    assert compiled["service_deployments"]["chat"]["template_id"] == "chat.service"
    assert compiled["service_deployments"]["chat"]["builtin_template"] is True
    assert set(compiled["persistent_containers"]) == {"example-cache"}
    assert set(compiled["host_federations"]) == {"workstation-federation"}

    # Capacity summary for example-linux1 (gateway 10 + vol 5 + chat 20 = 35 diskGiB)
    linux1_cap = compiled["capacity_summary"]["example-linux1"]
    assert linux1_cap["requested"] == {"cpuMillis": 2000, "memoryMiB": 3072, "diskGiB": 35}
    assert linux1_cap["remaining"] == {"cpuMillis": 6000, "memoryMiB": 13312, "diskGiB": 165}
    assert linux1_cap["volume_disk_gib"] == 5

    # Role bindings round-trip through fleet_manager.role_bindings.parse_bindings
    providers, bindings = parse_bindings(compiled["role_bindings"])
    assert len(providers) == 1
    assert providers[0].name == "komodo"
    assert providers[0].instance_ref == "example-komodo-core"
    assert providers[0].target == "example-linux1"
    by_role = {b.role: b for b in bindings}
    assert by_role["gateway"].implementation == "fleet-manager.gateway"
    assert by_role["chat"].implementation == "container.service"
    assert by_role["chat"].depends_on == ("gateway",)
    assert by_role["chat"].key_refs == ("domainIdentity",)

    # Deterministic regardless of document order
    docs = sample_documents()
    reversed_compiled = compile_manifest_documents(list(reversed(docs)))
    assert reversed_compiled["canonical_digest"] == compiled["canonical_digest"]
    assert canonical(reversed_compiled, output=True) == canonical(compiled, output=True)


def test_json_manifest_compiles_without_pyyaml_and_yaml_reports_clear_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = sample_documents()
    json_payload = json.dumps(docs).encode("utf-8")
    real_import = importlib.import_module

    def block_yaml(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "yaml":
            raise ImportError("yaml blocked for stdlib-only check")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("fleet_manager.manifest_parser.importlib.import_module", block_yaml)

    compiled_from_json = compile_manifest(json_payload)
    assert compiled_from_json["schema"] == COMPILED_SCHEMA
    assert compiled_from_json["fleet"]["name"] == "example-fleet"

    with pytest.raises(PlanError, match="PyYAML"):
        compile_manifest(sample_yaml())


def test_duplicate_yaml_and_json_keys_are_refused() -> None:
    dup_yaml = f"""
apiVersion: {MANIFEST_API_VERSION}
kind: Fleet
metadata:
  name: example-fleet
spec:
  controller: example-linux1
  controller: example-linux2
  releaseLock: v1
  deploymentManager:
    provider: komodo
    substrateRef: core
"""
    with pytest.raises(PlanError, match="duplicate"):
        compile_manifest(dup_yaml)

    dup_json = '{"apiVersion":"fleet.copilot-extensions.dev/v1","apiVersion":"fleet.copilot-extensions.dev/v1"}'
    with pytest.raises(PlanError, match="duplicate"):
        compile_manifest(dup_json)


@pytest.mark.parametrize(
    "kind,extra_key",
    [
        ("Fleet", "unexpected"),
        ("Machine", "dockerSocket"),
        ("ServiceDeployment", "rawCommand"),
        ("PersistentContainer", "shellScript"),
        ("HostFederation", "extraField"),
    ],
)
def test_unknown_keys_rejected_for_every_resource_kind(kind: str, extra_key: str) -> None:
    docs = sample_documents()
    target = next(doc for doc in docs if doc["kind"] == kind)
    target["spec"][extra_key] = "bad"
    with pytest.raises(PlanError, match="unsupported fields"):
        compile_manifest_documents(docs)


def test_duplicate_resource_identity_and_fleet_cardinality_rejected() -> None:
    docs = sample_documents()
    docs.append(copy.deepcopy(docs[1]))
    with pytest.raises(PlanError, match="duplicate"):
        compile_manifest_documents(docs)

    no_fleet = [doc for doc in sample_documents() if doc["kind"] != "Fleet"]
    with pytest.raises(PlanError, match="exactly one Fleet"):
        compile_manifest_documents(no_fleet)

    two_fleets = sample_documents()
    second_fleet = copy.deepcopy(two_fleets[0])
    second_fleet["metadata"]["name"] = "example-fleet-2"
    two_fleets.append(second_fleet)
    with pytest.raises(PlanError, match="exactly one Fleet"):
        compile_manifest_documents(two_fleets)


@pytest.mark.parametrize("runtime", ["docker", "Docker", "DOCKER", "containerd"])
def test_docker_and_unknown_container_runtimes_are_explicitly_refused(runtime: str) -> None:
    docs = sample_documents()
    machine = next(
        doc for doc in docs if doc["kind"] == "Machine" and doc["metadata"]["name"] == "example-linux1"
    )
    machine["spec"]["containerRuntime"] = runtime
    with pytest.raises(PlanError) as caught:
        compile_manifest_documents(docs)
    if runtime.lower() == "docker":
        assert "docker" in str(caught.value).lower()


def test_placement_on_none_runtime_or_missing_machine_is_refused() -> None:
    docs = sample_documents()
    chat = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "chat")
    chat["spec"]["placement"]["machine"] = "example-workstation"
    with pytest.raises(PlanError, match="containerRuntime 'none'"):
        compile_manifest_documents(docs)

    chat["spec"]["placement"]["machine"] = "nonexistent-machine"
    with pytest.raises(PlanError, match="undeclared Machine"):
        compile_manifest_documents(docs)


def test_wsl_machine_with_persistent_container_requires_cold_boot_keeper() -> None:
    docs = sample_documents()
    wsl = next(
        doc for doc in docs if doc["kind"] == "Machine" and doc["metadata"]["name"] == "example-mdb2-wsl"
    )
    wsl["spec"]["periphery"]["requiresColdBootKeeper"] = False
    with pytest.raises(PlanError, match="requiresColdBootKeeper"):
        compile_manifest_documents(docs)

    del wsl["spec"]["periphery"]
    with pytest.raises(PlanError, match="requiresColdBootKeeper"):
        compile_manifest_documents(docs)


@pytest.mark.parametrize("dimension", ["cpuMillis", "memoryMiB", "diskGiB"])
def test_capacity_budget_enforcement_per_machine_and_exact_fit(dimension: str) -> None:
    docs = sample_documents()
    linux1 = next(
        doc for doc in docs if doc["kind"] == "Machine" and doc["metadata"]["name"] == "example-linux1"
    )
    # gateway (10 + 5 vol) + chat (20) request (2000 cpu, 3072 mem, 35 disk)
    exact_totals = {"cpuMillis": 2000, "memoryMiB": 3072, "diskGiB": 35}
    linux1["spec"]["capacity"][dimension] = exact_totals[dimension]
    compiled = compile_manifest_documents(docs)
    assert compiled["capacity_summary"]["example-linux1"]["remaining"][dimension] == 0

    linux1["spec"]["capacity"][dimension] = exact_totals[dimension] - 1
    with pytest.raises(PlanError, match=f"capacity exceeded for {dimension}"):
        compile_manifest_documents(docs)


def test_plaintext_secrets_and_mutable_images_are_refused_without_leaking_values() -> None:
    secret_val = "ghp_superSecretPlaintextValue123456"

    docs = sample_documents()
    chat = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "chat")
    chat["spec"]["secrets"]["domainIdentity"] = secret_val
    with pytest.raises(PlanError, match="vault://") as caught:
        compile_manifest_documents(docs)
    assert secret_val not in str(caught.value)

    docs = sample_documents()
    gw = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "gateway")
    gw["spec"]["config"]["upstreamSetting"] = secret_val
    with pytest.raises(PlanError, match="plaintext secret") as caught:
        compile_manifest_documents(docs)
    assert secret_val not in str(caught.value)

    docs = sample_documents()
    gw = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "gateway")
    gw["spec"]["config"]["apiToken"] = "opaque-private-value"
    with pytest.raises(PlanError, match="secret fields are prohibited in config") as caught:
        compile_manifest_documents(docs)
    assert "opaque-private-value" not in str(caught.value)

    docs = sample_documents()
    gw = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "gateway")
    gw["spec"]["config"]["password"] = "raw-password-value"
    with pytest.raises(PlanError, match="secret fields are prohibited in config") as caught:
        compile_manifest_documents(docs)
    assert "raw-password-value" not in str(caught.value)

    docs = sample_documents()
    gw = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "gateway")
    gw["spec"]["config"]["indirectSecret"] = "vault://example-fleet/gateway/secret"
    with pytest.raises(PlanError, match="prohibited in config"):
        compile_manifest_documents(docs)

    docs = sample_documents()
    gw = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "gateway")
    gw["spec"]["config"]["normalKey"] = "vault://example-fleet/gateway/secret"
    with pytest.raises(PlanError, match="vault:// secret references are prohibited in config"):
        compile_manifest_documents(docs)

    docs = sample_documents()
    container = next(doc for doc in docs if doc["kind"] == "PersistentContainer")
    container["spec"]["image"] = "ghcr.io/example-user/example-cache:latest"
    with pytest.raises(PlanError, match="@sha256"):
        compile_manifest_documents(docs)


def test_dependency_cycles_duplicate_gateway_slots_and_bad_federation_refused() -> None:
    docs = sample_documents()
    gw = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "gateway")
    gw["spec"]["dependsOn"] = ["chat"]
    with pytest.raises(PlanError, match="cycle"):
        compile_manifest_documents(docs)

    docs = sample_documents()
    chat = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "chat")
    chat["spec"]["gateway"]["slot"] = "ingress-root"
    with pytest.raises(PlanError, match="gateway slot"):
        compile_manifest_documents(docs)

    docs = sample_documents()
    fed = next(doc for doc in docs if doc["kind"] == "HostFederation")
    fed["spec"]["selector"]["machines"].append("ghost-machine")
    with pytest.raises(PlanError, match="undeclared Machine"):
        compile_manifest_documents(docs)

    docs = sample_documents()
    fed = next(doc for doc in docs if doc["kind"] == "HostFederation")
    fed["spec"]["clients"]["unknown-client"] = True
    with pytest.raises(PlanError, match="unsupported client"):
        compile_manifest_documents(docs)


def test_cli_compile_manifest_outputs_canonical_json_without_mutating_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest_file = tmp_path / "fleet.yaml"
    manifest_file.write_text(sample_yaml(), encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    assert main(["compile-manifest", "--manifest", str(manifest_file)]) == 0
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["schema"] == COMPILED_SCHEMA
    assert parsed["fleet"]["name"] == "example-fleet"
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    bad_file = tmp_path / "bad.yaml"
    bad_file.write_text(sample_yaml().replace("podman-rootless-systemd", "docker"), encoding="utf-8")
    assert main(["compile-manifest", "--manifest", str(bad_file)]) == 1
    assert "docker" in capsys.readouterr().err.lower()


def test_yaml_aliases_anchors_and_deep_nesting_recursion_are_refused() -> None:
    alias_bomb = f"""
apiVersion: {MANIFEST_API_VERSION}
kind: Fleet
metadata:
  name: example-fleet
spec:
  controller: &c example-linux1
  releaseLock: *c
  deploymentManager:
    provider: komodo
    substrateRef: core
"""
    with pytest.raises(PlanError, match="anchor|alias"):
        compile_manifest(alias_bomb)

    deep_json = ('{"a":' * 5000) + "1" + ("}" * 5000)
    with pytest.raises(PlanError, match="nesting limit"):
        compile_manifest(deep_json)

    deep_yaml = "---\n" + ("[" * 1500) + ("]" * 1500)
    with pytest.raises(PlanError, match="nesting limit|invalid YAML"):
        compile_manifest(deep_yaml)


def test_pyproject_declares_manifest_yaml_extra_while_keeping_core_stdlib_only() -> None:
    import sys

    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib

    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    assert data["project"]["dependencies"] == []
    extras = data["project"]["optional-dependencies"]
    assert "manifest-yaml" in extras
    assert any(dep.startswith("PyYAML") for dep in extras["manifest-yaml"])
    assert any(dep.startswith("PyYAML") for dep in extras["dev"])


def test_credentials_schema_rejects_freeform_payloads_and_requires_vault_refs() -> None:
    docs = sample_documents()
    chat = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "chat")
    chat["spec"]["credentials"] = {
        "gatewayVaultBinding": "chat-vault-binding",
        "vaultRefs": {"appKey": "vault://example-fleet/chat/app-key"},
        "scopes": ["chat.read"],
    }
    compiled = compile_manifest_documents(docs)
    assert compiled["service_deployments"]["chat"]["credentials"]["gatewayVaultBinding"] == "chat-vault-binding"

    # Freeform arbitrary keys are rejected
    docs_freeform = sample_documents()
    chat_f = next(
        doc for doc in docs_freeform if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "chat"
    )
    chat_f["spec"]["credentials"] = {"arbitraryKey": "plaintext-credential-value"}
    with pytest.raises(PlanError, match="unsupported fields") as caught:
        compile_manifest_documents(docs_freeform)
    assert "plaintext-credential-value" not in str(caught.value)

    # Non-vault:// reference in known ref field is rejected
    docs_bad_ref = sample_documents()
    chat_b = next(
        doc for doc in docs_bad_ref if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "chat"
    )
    chat_b["spec"]["credentials"] = {"secretRef": "raw-token-string"}
    with pytest.raises(PlanError, match="vault://") as caught2:
        compile_manifest_documents(docs_bad_ref)
    assert "raw-token-string" not in str(caught2.value)


def test_volume_disk_sizes_count_toward_machine_capacity_budget() -> None:
    docs = sample_documents()
    wsl = next(
        doc for doc in docs if doc["kind"] == "Machine" and doc["metadata"]["name"] == "example-mdb2-wsl"
    )
    container = next(doc for doc in docs if doc["kind"] == "PersistentContainer")
    # requests.diskGiB = 10, volume sizeGiB = 25 => total 35 GiB
    container["spec"]["volumes"][0]["sizeGiB"] = 25
    wsl["spec"]["capacity"]["diskGiB"] = 35
    compiled = compile_manifest_documents(docs)
    assert compiled["capacity_summary"]["example-mdb2-wsl"]["requested"]["diskGiB"] == 35
    assert compiled["capacity_summary"]["example-mdb2-wsl"]["volume_disk_gib"] == 25
    assert compiled["capacity_summary"]["example-mdb2-wsl"]["remaining"]["diskGiB"] == 0

    wsl["spec"]["capacity"]["diskGiB"] = 34
    with pytest.raises(PlanError, match="capacity exceeded for diskGiB"):
        compile_manifest_documents(docs)


def test_wsl_machine_with_service_deployment_only_requires_cold_boot_keeper() -> None:
    docs = [doc for doc in sample_documents() if doc["kind"] != "PersistentContainer"]
    wsl = next(
        doc for doc in docs if doc["kind"] == "Machine" and doc["metadata"]["name"] == "example-mdb2-wsl"
    )
    chat = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "chat")
    chat["spec"]["placement"]["machine"] = "example-mdb2-wsl"
    wsl["spec"]["periphery"]["requiresColdBootKeeper"] = False
    with pytest.raises(PlanError, match="requiresColdBootKeeper"):
        compile_manifest_documents(docs)

    wsl["spec"]["periphery"]["requiresColdBootKeeper"] = True
    compiled = compile_manifest_documents(docs)
    assert compiled["service_deployments"]["chat"]["placement"]["machine"] == "example-mdb2-wsl"


def test_role_bindings_plan_cleanly_with_komodo_role_provider() -> None:
    from fleet_manager.komodo_roles import KomodoRoleProvider
    from fleet_manager.role_deployment import plan_role_deployment

    compiled = compile_manifest(sample_yaml())
    template = {
        "schema": "fleet-manager.template",
        "version": 1,
        "id": "example-template",
        "revision": "r1",
        "execution_hosts": 0,
        "roles": {
            "gateway": {"kind": "service", "required": True, "available": True},
            "chat": {"kind": "service", "required": True, "available": True},
        },
    }
    config = {
        "schema": "fleet-manager.config",
        "version": 1,
        "fleet_id": "example-fleet",
        "revision": "c1",
        "capacity": {"machine_limit": 3, "execution_hosts": 0},
        "roles": {"gateway": {}, "chat": {}},
        "extensions": {"role_bindings": compiled["role_bindings"]},
    }
    inventory = {
        "schema": "fleet-manager.inventory",
        "version": 1,
        "provider": "static",
        "revision": "i1",
        "fleet_id": "example-fleet",
        "observed_at": 100,
        "expires_at": 200,
        "complete": True,
        "creation_allowed": False,
        "quota_remaining": 0,
        "hosts": [
            {
                "id": "example-linux1",
                "owned": True,
                "ready": True,
                "roles": {"gateway": "ready", "chat": "ready"},
            }
        ],
    }
    result = plan_role_deployment(
        template,
        config,
        inventory,
        providers={"komodo": KomodoRoleProvider()},
        fleet_id="example-fleet",
        machine_limit=3,
        now=150,
    )
    assert result["status"] == "review-required"
    assert result["blockers"] == []
    projected_roles = [item["role"] for item in result["roles"]]
    assert projected_roles == ["gateway", "chat"]
    assert all(item["projection"]["resource_type"] == "Stack" for item in result["roles"])


def test_fleet_controller_must_be_a_declared_machine() -> None:
    docs = sample_documents()
    fleet = next(doc for doc in docs if doc["kind"] == "Fleet")
    fleet["spec"]["controller"] = "undeclared-controller-host"
    with pytest.raises(PlanError, match="Fleet.spec.controller references an undeclared Machine"):
        compile_manifest_documents(docs)


@pytest.mark.parametrize(
    "image,valid",
    [
        (f"registry.example:5000/team/image@{DIGEST_A}", True),
        (f"registry.example:5000/team/image:v1.2@{DIGEST_A}", True),
        (f"alpine@{DIGEST_A}", True),
        ("registry.example:5000/team/image:v1.2", False),
        (f"registry.example:99999/team/image@{DIGEST_A}", False),
        (f"registry.example:5000/team/../image@{DIGEST_A}", False),
    ],
)
def test_oci_image_digest_supports_optional_registry_port_and_rejects_invalid_refs(
    image: str,
    valid: bool,
) -> None:
    docs = sample_documents()
    container = next(doc for doc in docs if doc["kind"] == "PersistentContainer")
    container["spec"]["image"] = image
    if valid:
        compiled = compile_manifest_documents(docs)
        assert compiled["persistent_containers"]["example-cache"]["image"] == image
    else:
        with pytest.raises(PlanError):
            compile_manifest_documents(docs)


@pytest.mark.parametrize(
    "bad_mount",
    [
        "relative/host:/container:ro",
        {"hostPath": "relative/host", "mountPath": "/container", "readOnly": True},
        "/var/data:relative/container:ro",
        {"hostPath": "/var/data", "mountPath": "relative/container", "readOnly": True},
        "/var/../etc/shadow:/container:ro",
        {"hostPath": "/var/../etc/shadow", "mountPath": "/container", "readOnly": True},
        "/var/data:/app/../etc:rw",
        {"hostPath": "/var/data", "mountPath": "/app/../etc", "readOnly": False},
        f"/{'a' * 520}:/container:ro",
        {"hostPath": f"/{'a' * 520}", "mountPath": "/container", "readOnly": True},
    ],
)
def test_host_mounts_string_and_mapping_forms_enforce_identical_path_validation(
    bad_mount: object,
) -> None:
    docs = sample_documents()
    container = next(doc for doc in docs if doc["kind"] == "PersistentContainer")
    container["spec"]["hostMounts"] = [bad_mount]
    with pytest.raises(PlanError, match="normalized absolute path"):
        compile_manifest_documents(docs)

    docs_str = sample_documents()
    c_str = next(doc for doc in docs_str if doc["kind"] == "PersistentContainer")
    c_str["spec"]["hostMounts"] = ["/var/run/podman:/run/podman:ro"]
    docs_map = sample_documents()
    c_map = next(doc for doc in docs_map if doc["kind"] == "PersistentContainer")
    c_map["spec"]["hostMounts"] = [
        {"hostPath": "/var/run/podman", "mountPath": "/run/podman", "readOnly": True}
    ]
    assert (
        compile_manifest_documents(docs_str)["persistent_containers"]["example-cache"]["host_mounts"]
        == compile_manifest_documents(docs_map)["persistent_containers"]["example-cache"]["host_mounts"]
    )


def test_role_bindings_use_spec_role_when_deployment_name_differs_and_reject_duplicate_roles() -> None:
    from fleet_manager.komodo_roles import KomodoRoleProvider
    from fleet_manager.role_deployment import plan_role_deployment

    docs = sample_documents()
    gw = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "gateway")
    chat = next(doc for doc in docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "chat")
    gw["metadata"]["name"] = "gateway-prod"
    chat["metadata"]["name"] = "chat-prod"
    chat["spec"]["dependsOn"] = ["gateway-prod"]

    compiled = compile_manifest_documents(docs)
    bindings = compiled["role_bindings"]["bindings"]
    assert set(bindings.keys()) == {"gateway", "chat"}
    assert bindings["chat"]["resource"] == "chat-prod-stack"
    assert bindings["chat"]["depends_on"] == ["gateway"]

    template = {
        "schema": "fleet-manager.template",
        "version": 1,
        "id": "example-template",
        "revision": "r1",
        "execution_hosts": 0,
        "roles": {
            "gateway": {"kind": "service", "required": True, "available": True},
            "chat": {"kind": "service", "required": True, "available": True},
        },
    }
    config = {
        "schema": "fleet-manager.config",
        "version": 1,
        "fleet_id": "example-fleet",
        "revision": "c1",
        "capacity": {"machine_limit": 3, "execution_hosts": 0},
        "roles": {"gateway": {}, "chat": {}},
        "extensions": {"role_bindings": compiled["role_bindings"]},
    }
    inventory = {
        "schema": "fleet-manager.inventory",
        "version": 1,
        "provider": "static",
        "revision": "i1",
        "fleet_id": "example-fleet",
        "observed_at": 100,
        "expires_at": 200,
        "complete": True,
        "creation_allowed": False,
        "quota_remaining": 0,
        "hosts": [
            {
                "id": "example-linux1",
                "owned": True,
                "ready": True,
                "roles": {"gateway": "ready", "chat": "ready"},
            }
        ],
    }
    result = plan_role_deployment(
        template,
        config,
        inventory,
        providers={"komodo": KomodoRoleProvider()},
        fleet_id="example-fleet",
        machine_limit=3,
        now=150,
    )
    assert result["status"] == "review-required"
    assert result["blockers"] == []
    assert [item["role"] for item in result["roles"]] == ["gateway", "chat"]

    # Duplicate spec.role across two differently named ServiceDeployments is refused
    dup_docs = sample_documents()
    extra = copy.deepcopy(
        next(doc for doc in dup_docs if doc["kind"] == "ServiceDeployment" and doc["metadata"]["name"] == "chat")
    )
    extra["metadata"]["name"] = "chat-secondary"
    extra["spec"]["gateway"]["slot"] = "chat-route-2"
    extra["spec"]["gateway"]["pathPrefix"] = "/chat-2"
    dup_docs.append(extra)
    with pytest.raises(PlanError, match="duplicate ServiceDeployment spec.role"):
        compile_manifest_documents(dup_docs)


