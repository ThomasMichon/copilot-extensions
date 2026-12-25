"""Shared test doubles and manifest/release fixtures for reconciler tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from fleet_manager.manifest_compiler import MANIFEST_API_VERSION
from fleet_manager.node_journal import NodeJournal
from fleet_manager.reconciler import (
    CandidateRouteSpec,
    KomodoConvergeError,
    KomodoConvergeRequest,
    KomodoConvergeResult,
    KomodoTimeoutError,
    LiveGatewayRouteState,
    LiveKomodoState,
    ReadinessCheckResult,
    ReconcileState,
)
from fleet_manager.reconciler_approvals import bounded_derived_id, fallback_stack_id
from fleet_manager.suite_release import (
    build_suite_release_document,
    build_suite_release_lock,
    discover_service_contracts,
    generate_ed25519_keypair,
    resolve_host_app_versions,
    sign_suite_release,
    verify_suite_release,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REV_1 = "1111111111111111111111111111111111111111"
REV_2 = "2222222222222222222222222222222222222222"


def make_release(
    release_id: str,
    *,
    seed: int = 1,
    key_id: str = "suite-key",
    priv_key: bytes | None = None,
    pub_b64: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, str], bytes, str]:
    if priv_key is None or pub_b64 is None:
        priv_key, _pub, pub_b64 = generate_ed25519_keypair()
    contracts = discover_service_contracts(REPO_ROOT)
    host_apps = resolve_host_app_versions(REPO_ROOT)
    services: dict[str, dict[str, Any]] = {}
    for idx, (ref, entry) in enumerate(sorted(contracts.items()), start=1):
        c = entry["contract"]
        digest_hex = f"{seed * 100 + idx:064x}"
        services[ref] = {
            "service_id": c["service_id"],
            "domain": c["domain"],
            "template_id": c["template_id"],
            "image": f"{c['image_name']}@sha256:{digest_hex}",
            "service_contract_sha256": entry["contract_sha256"],
            "protocol_versions": c["protocol_versions"],
            "state_schema_version": c["state_compatibility"]["schema_version"],
            "compatible_from": c["state_compatibility"]["compatible_from"],
            "readiness_probe": c["readiness_probe"],
        }
    unsigned = build_suite_release_document(
        release_id=release_id,
        git_commit=REV_2,
        published_at=1797500000 + seed,
        host_apps=host_apps,
        services=services,
    )
    signed = sign_suite_release(unsigned, key_id=key_id, private_key_bytes=priv_key)
    trusted = {key_id: pub_b64}
    verified = verify_suite_release(signed, trusted_public_keys=trusted)
    lock = build_suite_release_lock(verified)
    return signed, lock, trusted, priv_key, pub_b64


def fleet_docs(
    *,
    release_lock: str,
    services: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [
        {
            "apiVersion": MANIFEST_API_VERSION,
            "kind": "Fleet",
            "metadata": {"name": "canary-fleet"},
            "spec": {
                "controller": "cde-1",
                "releaseLock": release_lock,
                "deploymentManager": {
                    "provider": "komodo",
                    "substrateRef": "komodo-core-1",
                },
            },
        },
        {
            "apiVersion": MANIFEST_API_VERSION,
            "kind": "Machine",
            "metadata": {"name": "cde-1"},
            "spec": {
                "substrate": "linux-cde",
                "os": "linux",
                "containerRuntime": "podman-rootless-systemd",
                "roleClass": "non-interactive",
                "capacity": {"cpuMillis": 8000, "memoryMiB": 16384, "diskGiB": 200},
            },
        },
        {
            "apiVersion": MANIFEST_API_VERSION,
            "kind": "Machine",
            "metadata": {"name": "cde-2"},
            "spec": {
                "substrate": "linux-cde",
                "os": "linux",
                "containerRuntime": "podman-rootless-systemd",
                "roleClass": "non-interactive",
                "capacity": {"cpuMillis": 8000, "memoryMiB": 16384, "diskGiB": 200},
            },
        },
        *services,
    ]


def service_doc(
    name: str,
    *,
    service_ref: str,
    machine: str = "cde-1",
    gateway: dict[str, Any] | None = None,
    secrets: dict[str, str] | None = None,
    credentials: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    image: str | None = None,
    external_exposure: dict[str, Any] | bool | None = None,
    depends_on: list[str] | None = None,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "role": name,
        "serviceRef": service_ref,
        "placement": {"machine": machine},
        "storage": {
            "generationPolicy": "preserve-on-delete",
            "volumes": [
                {
                    "name": f"{name}-state",
                    "mountPath": "/state",
                    "retentionPolicy": "preserve-on-delete",
                    "sizeGiB": 10,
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
    if config is not None:
        spec["config"] = config
    if image is not None:
        spec["image"] = image
    if external_exposure is not None:
        spec["externalExposure"] = external_exposure
    if depends_on is not None:
        spec["dependsOn"] = depends_on
    return {
        "apiVersion": MANIFEST_API_VERSION,
        "kind": "ServiceDeployment",
        "metadata": {"name": name},
        "spec": spec,
    }


class FakeHostProbe:
    def __init__(self, unreachable: set[str] | None = None) -> None:
        self.unreachable = set(unreachable or ())

    def is_reachable(self, machine: str) -> bool:
        return machine not in self.unreachable


class FakeGatewayAdapter:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.candidate_routes: dict[str, CandidateRouteSpec] = {}
        self.staging_key_to_route_id: dict[str, str] = {}
        self.serving_routes: dict[str, tuple[str, int]] = {}
        self.serving_route_meta: dict[str, dict[str, Any]] = {}
        self.serving_route_overrides: dict[str, LiveGatewayRouteState] = {}
        self.removed_candidates: list[tuple[str, str]] = []
        self.unrouted: list[str] = []
        self._counter = 0

    def inspect_candidate_route(self, service_name: str, *, staging_key: str) -> str | None:
        route_id = self.staging_key_to_route_id.get(staging_key)
        if route_id is not None and route_id in self.candidate_routes:
            spec = self.candidate_routes[route_id]
            if spec.service_name == service_name:
                return route_id
        return None

    def stage_candidate_route(self, spec: CandidateRouteSpec) -> str:
        assert spec.candidate_only is True
        if spec.staging_key:
            existing_id = self.staging_key_to_route_id.get(spec.staging_key)
            if existing_id is not None and existing_id in self.candidate_routes:
                self.events.append(f"gateway.stage_candidate:{spec.service_name}:g{spec.generation}")
                return existing_id
        self._counter += 1
        route_id = f"cand-{spec.service_name}-{self._counter}"
        self.candidate_routes[route_id] = spec
        if spec.staging_key:
            self.staging_key_to_route_id[spec.staging_key] = route_id
        self.events.append(f"gateway.stage_candidate:{spec.service_name}:g{spec.generation}")
        return route_id

    def flip_serving_route(
        self,
        service_name: str,
        *,
        candidate_route_id: str,
        generation: int,
        slot: str,
        path_prefix: str,
    ) -> str:
        serving_id = f"serving-{service_name}-g{generation}"
        cand = self.candidate_routes.get(candidate_route_id)
        self.serving_routes[service_name] = (serving_id, generation)
        self.serving_route_meta[service_name] = {
            "serving_route_id": serving_id,
            "generation": generation,
            "workload_id": cand.workload_id if cand is not None else None,
            "slot": slot,
            "path_prefix": path_prefix,
            "external_exposure": dict(cand.external_exposure) if cand is not None else None,
        }
        self.serving_route_overrides.pop(service_name, None)
        self.events.append(f"gateway.flip_serving:{service_name}:g{generation}")
        return serving_id

    def drain_and_fence_predecessor(
        self,
        service_name: str,
        *,
        predecessor_generation: int | None,
        active_generation: int,
    ) -> None:
        self.events.append(
            f"gateway.drain_fence:{service_name}:prev={predecessor_generation}->g{active_generation}"
        )

    def remove_candidate_route_by_staging_key(self, service_name: str, *, staging_key: str) -> None:
        route_id = self.staging_key_to_route_id.pop(staging_key, None)
        if route_id is not None:
            self.remove_candidate_route(service_name, candidate_route_id=route_id)

    def remove_candidate_route(self, service_name: str, *, candidate_route_id: str) -> None:
        resolved_id = self.staging_key_to_route_id.pop(candidate_route_id, candidate_route_id)
        for key, rid in list(self.staging_key_to_route_id.items()):
            if rid == resolved_id:
                self.staging_key_to_route_id.pop(key, None)
        self.removed_candidates.append((service_name, resolved_id))
        self.candidate_routes.pop(resolved_id, None)
        self.events.append(f"gateway.remove_candidate:{service_name}:{resolved_id}")

    def unroute_service(
        self,
        service_name: str,
        *,
        slot: str | None,
        path_prefix: str | None,
    ) -> None:
        self.unrouted.append(service_name)
        self.serving_routes.pop(service_name, None)
        self.serving_route_meta.pop(service_name, None)
        self.events.append(f"gateway.unroute:{service_name}")

    def inspect_serving_route(
        self,
        service_name: str,
        *,
        slot: str | None = None,
        path_prefix: str | None = None,
    ) -> LiveGatewayRouteState:
        self.events.append(f"gateway.inspect_serving:{service_name}")
        if service_name in self.serving_route_overrides:
            return self.serving_route_overrides[service_name]
        entry = self.serving_routes.get(service_name)
        if entry is None:
            return LiveGatewayRouteState(exists=False, healthy=False)
        meta = self.serving_route_meta.get(service_name, {})
        return LiveGatewayRouteState(
            exists=True,
            serving_route_id=entry[0],
            generation=entry[1],
            workload_id=meta.get("workload_id"),
            slot=meta.get("slot", slot),
            path_prefix=meta.get("path_prefix", path_prefix),
            external_exposure=meta.get("external_exposure"),
            healthy=True,
            readback_authoritative=True,
        )


class FakeKomodoAdapter:
    def __init__(
        self, events: list[str], *, journal_dir: Path, authority: str = "fleet-controller"
    ) -> None:
        self.events = events
        self.journal_dir = journal_dir
        self.authority = authority
        self.live_state: dict[str, LiveKomodoState] = {}
        self.timeout_services: set[str] = set()
        self.fail_converge_services: set[str] = set()
        self.readiness_overrides: dict[str, ReadinessCheckResult] = {}
        self.stopped_services: list[tuple[str, str, str | None, bool]] = []
        self.converge_requests: list[KomodoConvergeRequest] = []
        self.saw_unknown_journal_before_converge: dict[str, bool] = {}

    def inspect_resource(
        self,
        resource: str,
        *,
        machine: str,
        service_name: str,
        workload_id: str | None = None,
    ) -> LiveKomodoState:
        self.events.append(f"komodo.inspect:{service_name}")
        if workload_id and workload_id in self.live_state:
            return self.live_state[workload_id]
        return self.live_state.get(resource, LiveKomodoState(exists=False))

    def converge_stack(self, request: KomodoConvergeRequest) -> KomodoConvergeResult:
        assert request.disable_auto_update is True
        journal = NodeJournal(
            self.journal_dir / f"{request.machine}.sqlite3",
            authority=self.authority,
            installation="controller",
            target=request.machine,
            existing_only=True,
        )
        receipt = cast(Any, journal).inspect_named_external(resource=request.resource)
        self.saw_unknown_journal_before_converge[request.service_name] = (
            receipt is not None and receipt.to_dict()["status"] == "unknown"
        )
        self.converge_requests.append(request)
        self.events.append(f"komodo.converge:{request.service_name}:g{request.generation}")
        if request.service_name in self.timeout_services:
            self.timeout_services.remove(request.service_name)
            raise KomodoTimeoutError("simulated Komodo HTTP timeout")
        if request.service_name in self.fail_converge_services:
            raise KomodoConvergeError("simulated deterministic Komodo error")
        stack_id = fallback_stack_id(request.workload_id or request.service_name)
        res_ref = bounded_derived_id(
            "res",
            request.service_name,
            f"g{request.generation}",
            raw=f"res-{request.service_name}-g{request.generation}",
        )
        state_entry = LiveKomodoState(
            exists=True,
            stack_id=stack_id,
            workload_id=request.workload_id,
            operation_id=request.operation_id,
            deployment_digest=request.deployment_digest,
            running_image=request.image,
            running_image_digest=request.image_digest,
            generation=request.generation,
            auto_update_enabled=False,
            healthy=True,
            state_schema_version=1,
            in_progress=False,
            result_ref=res_ref,
        )
        self.live_state[request.resource] = state_entry
        if request.workload_id:
            self.live_state[request.workload_id] = state_entry
        return KomodoConvergeResult(
            stack_id=stack_id,
            container_id=f"ctr-{request.workload_id or request.service_name}",
            image=request.image,
            auto_update_disabled=True,
            result_ref=res_ref,
            workload_id=request.workload_id,
        )

    def verify_candidate_readiness(
        self,
        service_name: str,
        *,
        machine: str,
        resource: str,
        stack_id: str,
        expected_image: str,
        expected_state_schema: int,
        compatible_from: int,
    ) -> ReadinessCheckResult:
        self.events.append(f"komodo.readiness:{service_name}")
        if service_name in self.readiness_overrides:
            return self.readiness_overrides[service_name]
        for state_entry in self.live_state.values():
            if state_entry.stack_id == stack_id and not state_entry.healthy:
                return ReadinessCheckResult(
                    ready=False,
                    state_compatible=True,
                    observed_state_schema=state_entry.state_schema_version or expected_state_schema,
                    reason="candidate-unhealthy",
                )
        return ReadinessCheckResult(
            ready=True,
            state_compatible=True,
            observed_state_schema=expected_state_schema,
        )

    def stop_service(
        self,
        service_name: str,
        *,
        machine: str,
        resource: str,
        preserve_volumes: bool = True,
        workload_id: str | None = None,
        stack_id: str | None = None,
    ) -> None:
        assert preserve_volumes is True
        self.stopped_services.append((service_name, machine, workload_id, preserve_volumes))
        self.events.append(
            f"komodo.stop:{service_name}:{workload_id}:preserve_volumes={preserve_volumes}"
        )


def admitted_state(
    manifest: dict[str, Any],
    **kwargs: Any,
) -> ReconcileState:
    """Create a ReconcileState seeded with a durably admitted compiled manifest baseline."""
    return ReconcileState(
        admitted_manifest_digest=str(manifest["canonical_digest"]),
        admitted_manifest=manifest,
        **kwargs,
    )


def seed_admitted_state(
    state_path: Path,
    manifest: dict[str, Any],
    **kwargs: Any,
) -> ReconcileState:
    """Persist a durably admitted manifest baseline to state_path for post-bootstrap tests."""
    seeded = admitted_state(manifest, **kwargs)
    seeded.save(state_path)
    return seeded


def journal_factory(journal_dir: Path) -> Any:
    def _open(machine: str) -> NodeJournal:
        return NodeJournal(
            journal_dir / f"{machine}.sqlite3",
            authority="fleet-controller",
            installation="controller",
            target=machine,
        )

    cast(Any, _open).journal_dir = journal_dir
    return _open
