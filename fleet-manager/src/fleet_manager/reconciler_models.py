"""Contracts, adapter protocols, durable state/checkpoint models, and admission helpers."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from .admission_policy import validate_compiled_manifest
from .planning import MAX_ITEMS, MAX_PLAN_BYTES, PlanError, canonical, record
from .reconciler_approvals import (
    EXPLICIT_APPROVALS_SCHEMA, EXPLICIT_APPROVALS_VERSION,
    ROLLBACK_APPROVAL_SCHEMA, ROLLBACK_APPROVAL_VERSION,
    AdmissionTransitionResult, admit_manifest_transition,
    verify_signed_rollback_approval,
)
from .suite_release import VerifiedSuiteRelease

RECONCILE_REPORT_SCHEMA = "fleet-manager.reconcile-report"
RECONCILE_REPORT_VERSION = 1
RECONCILE_STATE_SCHEMA = "fleet-manager.reconcile-state"
RECONCILE_STATE_VERSION = 1

CUTOVER_PHASES: tuple[str, ...] = (
    "staging_pending", "staged_candidate", "converged_candidate",
    "verified_candidate", "flipped_serving", "drained_predecessor", "committed",
)


class KomodoTimeoutError(TimeoutError):
    """Raised when a Komodo convergence call times out with uncertain outcome."""


class KomodoConvergeError(RuntimeError):
    """Raised when a Komodo convergence call fails deterministically."""


def _default_external_exposure() -> dict[str, Any]:
    return {"enabled": False, "gateway_external": False, "ports": [], "hostname": None}


def _load_optional_external_exposure(raw: object) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise PlanError("invalid external_exposure in reconcile state")
    raw_ports = raw.get("ports", ())
    if not isinstance(raw_ports, (list, tuple)) or any(
        isinstance(p, bool) or not isinstance(p, int) for p in raw_ports
    ):
        raise PlanError("invalid external_exposure.ports in reconcile state")
    raw_host = raw.get("hostname")
    if raw_host is not None and not isinstance(raw_host, str):
        raise PlanError("invalid external_exposure.hostname in reconcile state")
    return {
        "enabled": bool(raw.get("enabled", False)),
        "gateway_external": bool(raw.get("gateway_external", False)),
        "ports": sorted({int(p) for p in raw_ports}),
        "hostname": raw_host if raw_host else None,
    }


@dataclass(frozen=True)
class CandidateRouteSpec:
    """Candidate-only Gateway route + scoped Vault grants staged in Step A (AF-06)."""

    service_name: str
    machine: str
    slot: str
    path_prefix: str
    generation: int
    image: str
    vault_grants: tuple[str, ...]
    candidate_only: bool = True
    workload_id: str = ""
    external_exposure: Mapping[str, Any] = field(default_factory=_default_external_exposure)
    staging_key: str = ""
    secret_bindings: Mapping[str, str] = field(default_factory=dict)
    credential_bindings: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LiveKomodoState:
    """Readback of live Komodo Stack state for timeout/crash recovery."""

    exists: bool
    stack_id: str | None = None
    workload_id: str | None = None
    operation_id: str | None = None
    deployment_digest: str | None = None
    running_image: str | None = None
    running_image_digest: str | None = None
    generation: int | None = None
    auto_update_enabled: bool = False
    healthy: bool = False
    state_schema_version: int | None = None
    in_progress: bool = False
    readback_authoritative: bool = True
    definitively_not_mutated: bool = False
    result_ref: str | None = None


@dataclass(frozen=True)
class LiveGatewayRouteState:
    """Readback of live Gateway serving route state for drift verification."""

    exists: bool
    serving_route_id: str | None = None
    generation: int | None = None
    workload_id: str | None = None
    slot: str | None = None
    path_prefix: str | None = None
    external_exposure: Mapping[str, Any] | None = None
    healthy: bool = True
    readback_authoritative: bool = True


@dataclass(frozen=True)
class KomodoConvergeRequest:
    """Serialized per-resource Komodo Stack convergence request with distinct candidate identity."""

    service_name: str
    machine: str
    resource: str
    generation: int
    image: str
    image_digest: str
    config: Mapping[str, Any]
    volumes: tuple[Mapping[str, Any], ...]
    resources: Mapping[str, Any]
    operation_id: str
    deployment_digest: str
    disable_auto_update: bool = True
    workload_id: str = ""
    workload_slot: str = "slot-a"
    config_mounts: tuple[Mapping[str, Any], ...] = ({"path": "/config", "read_only": True},)
    state_mount_custody: Mapping[str, Any] = field(default_factory=dict)
    readiness_probe: Mapping[str, Any] | None = None
    suite_release_sha256: str = ""
    external_exposure: Mapping[str, Any] = field(default_factory=_default_external_exposure)
    secret_bindings: Mapping[str, str] = field(default_factory=dict)
    credential_bindings: Mapping[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class KomodoConvergeResult:
    """Result returned by Komodo convergence after disabling auto-update."""

    stack_id: str
    container_id: str
    image: str
    auto_update_disabled: bool
    result_ref: str
    workload_id: str = ""


@dataclass(frozen=True)
class ReadinessCheckResult:
    """Step C candidate readiness and state-schema compatibility verdict."""

    ready: bool
    state_compatible: bool
    observed_state_schema: int | None = None
    reason: str | None = None


class HostProbeAdapter(Protocol):
    """Reachability probe classifying hosts; unreachable is always unknown, never absent."""

    def is_reachable(self, machine: str) -> bool: ...


class GatewayRouteAdapter(Protocol):
    """Gateway control-plane route staging, promotion, fencing, and unrouting."""

    def stage_candidate_route(self, spec: CandidateRouteSpec) -> str: ...

    def flip_serving_route(
        self,
        service_name: str,
        *,
        candidate_route_id: str,
        generation: int,
        slot: str,
        path_prefix: str,
    ) -> str: ...

    def drain_and_fence_predecessor(
        self,
        service_name: str,
        *,
        predecessor_generation: int | None,
        active_generation: int,
    ) -> None: ...

    def remove_candidate_route(self, service_name: str, *, candidate_route_id: str) -> None: ...

    def unroute_service(
        self,
        service_name: str,
        *,
        slot: str | None,
        path_prefix: str | None,
    ) -> None: ...

    def inspect_serving_route(
        self,
        service_name: str,
        *,
        slot: str | None = None,
        path_prefix: str | None = None,
    ) -> LiveGatewayRouteState: ...


class KomodoConvergenceAdapter(Protocol):
    """Komodo Stack readback, serialized convergence, readiness checks, and volume-safe stop."""

    def inspect_resource(
        self,
        resource: str,
        *,
        machine: str,
        service_name: str,
        workload_id: str | None = None,
    ) -> LiveKomodoState: ...

    def converge_stack(self, request: KomodoConvergeRequest) -> KomodoConvergeResult: ...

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
    ) -> ReadinessCheckResult: ...

    def stop_service(
        self,
        service_name: str,
        *,
        machine: str,
        resource: str,
        preserve_volumes: bool = True,
        workload_id: str | None = None,
        stack_id: str | None = None,
    ) -> None: ...


@dataclass(frozen=True)
class ReleaseFloor:
    """Persisted monotonic suite-release floor preventing unapproved downgrades/rollbacks."""

    release_id: str
    suite_release_sha256: str
    published_at: int
    git_commit: str
    superseded_release_sha256s: tuple[str, ...] = ()
    superseded_published_at: Mapping[str, int] = field(default_factory=dict)
    high_water_published_at: int | None = None

    def __post_init__(self) -> None:
        if (
            len(self.superseded_release_sha256s) > MAX_ITEMS
            or len(self.superseded_published_at) > MAX_ITEMS
        ):
            raise PlanError("invalid release_floor in reconcile state")
        min_hw = max([self.published_at, *self.superseded_published_at.values()])
        hw = min_hw if self.high_water_published_at is None else self.high_water_published_at
        if isinstance(hw, bool) or not isinstance(hw, int) or hw < self.published_at:
            raise PlanError("invalid release_floor in reconcile state")
        object.__setattr__(self, "high_water_published_at", hw)

    @property
    def effective_high_water_published_at(self) -> int:
        return (
            self.published_at
            if self.high_water_published_at is None
            else self.high_water_published_at
        )

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "release_id": self.release_id,
            "suite_release_sha256": self.suite_release_sha256,
            "published_at": self.published_at,
            "high_water_published_at": self.effective_high_water_published_at,
            "git_commit": self.git_commit,
            "superseded_release_sha256s": list(self.superseded_release_sha256s),
        }
        if self.superseded_published_at:
            payload["superseded_published_at"] = dict(self.superseded_published_at)
        return payload

    @classmethod
    def from_dict(cls, raw: object) -> ReleaseFloor:
        if not isinstance(raw, Mapping):
            raise PlanError("invalid release_floor in reconcile state")
        required = ("release_id", "suite_release_sha256", "published_at", "git_commit")
        if any(key not in raw for key in required):
            raise PlanError("invalid release_floor in reconcile state")
        release_id, suite_sha = raw["release_id"], raw["suite_release_sha256"]
        published_at, git_commit = raw["published_at"], raw["git_commit"]
        if (
            not isinstance(release_id, str) or not release_id
            or not isinstance(suite_sha, str) or not suite_sha
            or isinstance(published_at, bool) or not isinstance(published_at, int)
            or not isinstance(git_commit, str) or not git_commit
        ):
            raise PlanError("invalid release_floor in reconcile state")
        superseded = raw.get("superseded_release_sha256s", [])
        if (
            not isinstance(superseded, (list, tuple))
            or len(superseded) > MAX_ITEMS
            or any(not isinstance(item, str) or not item for item in superseded)
        ):
            raise PlanError("invalid release_floor in reconcile state")
        raw_ts = raw.get("superseded_published_at", {})
        if (
            not isinstance(raw_ts, Mapping)
            or len(raw_ts) > MAX_ITEMS
            or any(
                not isinstance(k, str) or not k or isinstance(v, bool) or not isinstance(v, int)
                for k, v in raw_ts.items()
            )
        ):
            raise PlanError("invalid release_floor in reconcile state")
        raw_hw = raw.get("high_water_published_at")
        if raw_hw is None:
            high_water = max([published_at, *raw_ts.values()])
        elif isinstance(raw_hw, bool) or not isinstance(raw_hw, int) or raw_hw < published_at:
            raise PlanError("invalid release_floor in reconcile state")
        else:
            high_water = raw_hw
        return cls(
            release_id=release_id,
            suite_release_sha256=suite_sha,
            published_at=published_at,
            git_commit=git_commit,
            superseded_release_sha256s=tuple(superseded),
            superseded_published_at=dict(raw_ts),
            high_water_published_at=high_water,
        )


def _opt_str(raw: Mapping[str, Any], key: str) -> str | None:
    val = raw.get(key)
    return str(val) if val is not None else None


def _opt_int(raw: Mapping[str, Any], key: str) -> int | None:
    val = raw.get(key)
    return int(val) if val is not None else None


@dataclass(frozen=True)
class LastKnownGood:
    """Independent per-service last-known-good generation, workload identity, and serving route."""

    service_name: str
    machine: str
    generation: int
    image: str
    stack_id: str
    serving_route_id: str | None
    slot: str | None
    path_prefix: str | None
    state_schema_version: int
    workload_id: str = ""
    deployment_digest: str = ""
    suite_release_sha256: str = ""
    converge_digest: str = ""
    external_exposure: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "service_name": self.service_name, "machine": self.machine,
            "generation": self.generation, "image": self.image, "stack_id": self.stack_id,
            "workload_id": self.workload_id, "serving_route_id": self.serving_route_id,
            "slot": self.slot, "path_prefix": self.path_prefix,
            "state_schema_version": self.state_schema_version,
            "deployment_digest": self.deployment_digest,
            "suite_release_sha256": self.suite_release_sha256,
            "converge_digest": self.converge_digest,
            "external_exposure": copy.deepcopy(self.external_exposure),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LastKnownGood:
        return cls(
            service_name=str(raw["service_name"]), machine=str(raw["machine"]),
            generation=int(raw["generation"]), image=str(raw["image"]),
            stack_id=str(raw["stack_id"]), serving_route_id=_opt_str(raw, "serving_route_id"),
            slot=_opt_str(raw, "slot"), path_prefix=_opt_str(raw, "path_prefix"),
            state_schema_version=int(raw["state_schema_version"]),
            workload_id=str(raw.get("workload_id", "")),
            deployment_digest=str(raw.get("deployment_digest", "")),
            suite_release_sha256=str(raw.get("suite_release_sha256", "")),
            converge_digest=str(raw.get("converge_digest", "")),
            external_exposure=_load_optional_external_exposure(raw.get("external_exposure")),
        )


@dataclass(frozen=True)
class CutoverCheckpoint:
    """Durable per-service cutover progress enabling crash-after-flip resume."""

    service_name: str
    phase: str
    machine: str
    generation: int
    candidate_workload_id: str
    candidate_route_id: str
    image: str
    slot: str
    path_prefix: str
    state_schema_version: int
    compatible_from: int
    desired_digest: str
    suite_release_sha256: str
    suite_release_id: str = ""
    suite_release_published_at: int | None = None
    suite_release_git_commit: str = ""
    candidate_stack_id: str | None = None
    serving_route_id: str | None = None
    operation_id: str | None = None
    converge_digest: str = ""
    predecessor_generation: int | None = None
    predecessor_machine: str | None = None
    predecessor_workload_id: str | None = None
    predecessor_stack_id: str | None = None
    predecessor_route_id: str | None = None
    teardown_pending: bool = False
    external_exposure: dict[str, Any] | None = None
    staging_key: str = ""
    drain_timeout_attempts: int = 0

    def __post_init__(self) -> None:
        if self.phase not in CUTOVER_PHASES:
            raise PlanError(f"unsupported cutover phase: {self.phase}")
        if self.drain_timeout_attempts < 0:
            raise PlanError("drain_timeout_attempts must be non-negative")

    def as_dict(self) -> dict[str, Any]:
        return {
            "service_name": self.service_name,
            "phase": self.phase,
            "machine": self.machine,
            "generation": self.generation,
            "candidate_workload_id": self.candidate_workload_id,
            "candidate_route_id": self.candidate_route_id,
            "image": self.image,
            "slot": self.slot,
            "path_prefix": self.path_prefix,
            "state_schema_version": self.state_schema_version,
            "compatible_from": self.compatible_from,
            "desired_digest": self.desired_digest,
            "suite_release_sha256": self.suite_release_sha256,
            "suite_release_id": self.suite_release_id,
            "suite_release_published_at": self.suite_release_published_at,
            "suite_release_git_commit": self.suite_release_git_commit,
            "candidate_stack_id": self.candidate_stack_id,
            "serving_route_id": self.serving_route_id,
            "operation_id": self.operation_id,
            "converge_digest": self.converge_digest,
            "predecessor_generation": self.predecessor_generation,
            "predecessor_machine": self.predecessor_machine,
            "predecessor_workload_id": self.predecessor_workload_id,
            "predecessor_stack_id": self.predecessor_stack_id,
            "predecessor_route_id": self.predecessor_route_id,
            "teardown_pending": self.teardown_pending,
            "external_exposure": copy.deepcopy(self.external_exposure),
            "staging_key": self.staging_key,
            "drain_timeout_attempts": self.drain_timeout_attempts,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CutoverCheckpoint:
        return cls(
            service_name=str(raw["service_name"]),
            phase=str(raw["phase"]),
            machine=str(raw["machine"]),
            generation=int(raw["generation"]),
            candidate_workload_id=str(raw["candidate_workload_id"]),
            candidate_route_id=str(raw["candidate_route_id"]),
            image=str(raw["image"]),
            slot=str(raw["slot"]),
            path_prefix=str(raw["path_prefix"]),
            state_schema_version=int(raw["state_schema_version"]),
            compatible_from=int(raw["compatible_from"]),
            desired_digest=str(raw["desired_digest"]),
            suite_release_sha256=str(raw["suite_release_sha256"]),
            suite_release_id=str(raw.get("suite_release_id", "")),
            suite_release_published_at=_opt_int(raw, "suite_release_published_at"),
            suite_release_git_commit=str(raw.get("suite_release_git_commit", "")),
            candidate_stack_id=_opt_str(raw, "candidate_stack_id"),
            serving_route_id=_opt_str(raw, "serving_route_id"),
            operation_id=_opt_str(raw, "operation_id"),
            converge_digest=str(raw.get("converge_digest", "")),
            predecessor_generation=_opt_int(raw, "predecessor_generation"),
            predecessor_machine=_opt_str(raw, "predecessor_machine"),
            predecessor_workload_id=_opt_str(raw, "predecessor_workload_id"),
            predecessor_stack_id=_opt_str(raw, "predecessor_stack_id"),
            predecessor_route_id=_opt_str(raw, "predecessor_route_id"),
            teardown_pending=bool(raw.get("teardown_pending", False)),
            external_exposure=_load_optional_external_exposure(raw.get("external_exposure")),
            staging_key=str(raw.get("staging_key", "")),
            drain_timeout_attempts=int(raw.get("drain_timeout_attempts", 0)),
        )


@dataclass(frozen=True)
class PendingRetirement:
    """Durable record of a predecessor workload awaiting retirement once its host returns."""

    service_name: str
    machine: str
    workload_id: str
    stack_id: str | None = None
    generation: int | None = None
    route_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "service_name": self.service_name, "machine": self.machine,
            "workload_id": self.workload_id, "stack_id": self.stack_id,
            "generation": self.generation, "route_id": self.route_id,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PendingRetirement:
        return cls(
            service_name=str(raw["service_name"]), machine=str(raw["machine"]),
            workload_id=str(raw["workload_id"]), stack_id=_opt_str(raw, "stack_id"),
            generation=_opt_int(raw, "generation"), route_id=_opt_str(raw, "route_id"),
        )


def _is_sha256_hex(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _no_dup_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PlanError("input contains duplicate JSON keys")
        result[key] = value
    return result


MAX_PENDING_RETIREMENTS = 4096
MAX_OBSERVED_SERVICES = 4096


def _validate_observed_mapping(raw: object, *, label: str) -> None:
    if not isinstance(raw, Mapping) or len(raw) > MAX_OBSERVED_SERVICES:
        raise PlanError(f"{label} mapping exceeds bounds")
    for key, item in raw.items():
        if not isinstance(key, str) or len(key.encode("utf-8")) > 256:
            raise PlanError(f"{label} key exceeds bounds")
        canonical(item)


def _validate_snapshot_bounds(payload: Mapping[str, Any]) -> None:
    excluded = ("admitted_manifest", "pending_retirements", "last_known_good", "active_cutovers")
    canonical({k: v for k, v in payload.items() if k not in excluded})
    for label in ("last_known_good", "active_cutovers"):
        if label in payload:
            _validate_observed_mapping(payload[label], label=label)
    if "pending_retirements" in payload:
        raw_retirements = payload["pending_retirements"]
        if not isinstance(raw_retirements, list) or len(raw_retirements) > MAX_PENDING_RETIREMENTS:
            raise PlanError("pending_retirements collection exceeds bounds")
        for item in raw_retirements:
            canonical(item)
    if "admitted_manifest" in payload:
        canonical(payload["admitted_manifest"], output=True)


@dataclass
class ReconcileState:
    """Durable controller state preserving last_known_good, cutovers, retirements, floor & admitted manifest."""

    last_known_good: dict[str, LastKnownGood] = field(default_factory=dict)
    active_cutovers: dict[str, CutoverCheckpoint] = field(default_factory=dict)
    release_floor: ReleaseFloor | None = None
    pending_retirements: list[PendingRetirement] = field(default_factory=list)
    admitted_manifest_digest: str | None = None
    admitted_manifest: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.admitted_manifest is not None:
            validated = validate_compiled_manifest(self.admitted_manifest, "admitted_manifest")
            manifest_digest = str(validated["canonical_digest"])
            if self.admitted_manifest_digest is None:
                self.admitted_manifest_digest = manifest_digest
            elif self.admitted_manifest_digest != manifest_digest:
                raise PlanError("admitted_manifest_digest does not match admitted_manifest")
            self.admitted_manifest = copy.deepcopy(validated)
        if self.admitted_manifest_digest is not None and not _is_sha256_hex(
            self.admitted_manifest_digest
        ):
            raise PlanError("invalid admitted_manifest_digest in reconcile state")

    def as_dict(self) -> dict[str, Any]:
        return {name: item.as_dict() for name, item in sorted(self.last_known_good.items())}

    def snapshot_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": RECONCILE_STATE_SCHEMA,
            "version": RECONCILE_STATE_VERSION,
            "release_floor": self.release_floor.as_dict() if self.release_floor is not None else None,
            "last_known_good": self.as_dict(),
            "active_cutovers": {name: cp.as_dict() for name, cp in sorted(self.active_cutovers.items())},
            "pending_retirements": [item.as_dict() for item in self.pending_retirements],
            "admitted_manifest_digest": self.admitted_manifest_digest,
        }
        if self.admitted_manifest is not None:
            payload["admitted_manifest"] = copy.deepcopy(self.admitted_manifest)
        return payload

    def _snapshot_fits_bounds(self, payload: Mapping[str, Any]) -> bool:
        try:
            _validate_snapshot_bounds(payload)
        except PlanError:
            return False
        rendered = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        return len(rendered) <= MAX_PLAN_BYTES

    def can_accept_pending_retirement(self, pending: PendingRetirement) -> bool:
        """Return whether persisting one more deferred predecessor retirement fits state bounds."""
        if pending in self.pending_retirements:
            return True
        if len(self.pending_retirements) + 1 > MAX_PENDING_RETIREMENTS:
            return False
        payload = self.snapshot_dict()
        payload["pending_retirements"] = [*payload["pending_retirements"], pending.as_dict()]
        return self._snapshot_fits_bounds(payload)

    def can_accept_observed_service(
        self, service_name: str, *, checkpoint: CutoverCheckpoint | None = None,
        lkg: LastKnownGood | None = None, require_cutover_slot: bool = False,
    ) -> bool:
        """Return whether persisting observed cutover/LKG records for service fits state bounds."""
        if (checkpoint is not None or require_cutover_slot) and service_name not in self.active_cutovers:
            if len(self.active_cutovers) + 1 > MAX_OBSERVED_SERVICES:
                return False
        if lkg is not None and service_name not in self.last_known_good:
            if len(self.last_known_good) + 1 > MAX_OBSERVED_SERVICES:
                return False
        payload = self.snapshot_dict()
        if checkpoint is not None:
            payload["active_cutovers"] = {**payload["active_cutovers"], service_name: checkpoint.as_dict()}
        if lkg is not None:
            payload["last_known_good"] = {**payload["last_known_good"], service_name: lkg.as_dict()}
        return self._snapshot_fits_bounds(payload)

    def save(self, path: Path) -> None:
        """Atomically persist controller state next to target path."""
        target = Path(path).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.snapshot_dict()
        _validate_snapshot_bounds(payload)
        rendered = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        if len(rendered) > MAX_PLAN_BYTES:
            raise PlanError("controller state exceeds byte limit")
        tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        tmp.write_bytes(rendered)
        os.replace(tmp, target)

    @classmethod
    def load(cls, path: Path) -> ReconcileState:
        """Load durable controller state from disk; returns empty state if path does not exist."""
        target = Path(path).resolve()
        if not target.exists():
            return cls()
        try:
            raw_bytes = target.read_bytes()
        except OSError as exc:
            raise PlanError("controller state file could not be read") from exc
        if len(raw_bytes) > MAX_PLAN_BYTES:
            raise PlanError("controller state exceeds byte limit")
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"), object_pairs_hook=_no_dup_pairs)
        except PlanError:
            raise
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise PlanError("invalid bounded JSON input") from exc
        record(
            parsed, RECONCILE_STATE_SCHEMA,
            {"release_floor", "last_known_good", "active_cutovers"},
            {"pending_retirements", "admitted_manifest_digest", "admitted_manifest"},
        )
        assert isinstance(parsed, dict)
        _validate_snapshot_bounds(parsed)
        raw_floor = parsed["release_floor"]
        if raw_floor is None:
            floor = None
        elif isinstance(raw_floor, Mapping):
            floor = ReleaseFloor.from_dict(raw_floor)
        else:
            raise PlanError("invalid release_floor in reconcile state")
        raw_lkg, raw_cutovers = parsed["last_known_good"], parsed["active_cutovers"]
        raw_retirements = parsed.get("pending_retirements", [])
        if not isinstance(raw_lkg, Mapping) or not isinstance(raw_cutovers, Mapping) or not isinstance(raw_retirements, list):
            raise PlanError("controller state sections have invalid types")
        raw_admitted_digest = parsed.get("admitted_manifest_digest")
        if raw_admitted_digest is not None and not _is_sha256_hex(raw_admitted_digest):
            raise PlanError("invalid admitted_manifest_digest in reconcile state")
        raw_admitted_manifest = parsed.get("admitted_manifest")
        admitted_manifest: dict[str, Any] | None = None
        if raw_admitted_manifest is not None:
            if not isinstance(raw_admitted_manifest, Mapping) or raw_admitted_digest is None:
                raise PlanError("invalid admitted_manifest in reconcile state")
            admitted_manifest = validate_compiled_manifest(raw_admitted_manifest, "admitted_manifest")
            if str(admitted_manifest["canonical_digest"]) != raw_admitted_digest:
                raise PlanError("admitted_manifest_digest does not match admitted_manifest")
        return cls(
            last_known_good={str(k): LastKnownGood.from_dict(v) for k, v in raw_lkg.items()},
            active_cutovers={str(k): CutoverCheckpoint.from_dict(v) for k, v in raw_cutovers.items()},
            release_floor=floor,
            pending_retirements=[PendingRetirement.from_dict(item) for item in raw_retirements],
            admitted_manifest_digest=str(raw_admitted_digest) if raw_admitted_digest is not None else None,
            admitted_manifest=admitted_manifest,
        )


@dataclass(frozen=True)
class ServiceReconcileOutcome:
    """Outcome for one service during a reconcile pass."""

    service_name: str
    machine: str
    action: str
    status: str
    generation: int | None = None
    image: str | None = None
    workload_id: str | None = None
    candidate_route_id: str | None = None
    serving_route_id: str | None = None
    recovered_from_unknown: bool = False
    resumed_from_phase: str | None = None
    volumes_preserved: bool = True
    volumes_deleted: bool = False
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "service_name": self.service_name, "machine": self.machine,
            "action": self.action, "status": self.status, "generation": self.generation,
            "image": self.image, "workload_id": self.workload_id,
            "candidate_route_id": self.candidate_route_id, "serving_route_id": self.serving_route_id,
            "recovered_from_unknown": self.recovered_from_unknown,
            "resumed_from_phase": self.resumed_from_phase,
            "volumes_preserved": self.volumes_preserved,
            "volumes_deleted": self.volumes_deleted, "reason": self.reason,
        }


MAX_OBSERVED_HOSTS = MAX_OBSERVED_SERVICES * 2 + MAX_PENDING_RETIREMENTS


def _canonical_reconcile_report(payload: Mapping[str, Any]) -> bytes:
    """Serialize reconcile reports with reconcile-specific observed-service and host bounds."""
    excluded = ("outcomes", "last_known_good", "host_states")
    canonical({k: v for k, v in payload.items() if k not in excluded}, output=True)
    _validate_observed_mapping(payload["last_known_good"], label="last_known_good")
    raw_hosts = payload["host_states"]
    if not isinstance(raw_hosts, Mapping) or len(raw_hosts) > MAX_OBSERVED_HOSTS:
        raise PlanError("reconcile report host_states exceed bounds")
    for host_key, host_val in raw_hosts.items():
        if (
            not isinstance(host_key, str) or len(host_key.encode("utf-8")) > 256
            or not isinstance(host_val, str) or len(host_val.encode("utf-8")) > 256
        ):
            raise PlanError("reconcile report host_states entry exceeds bounds")
    raw_outcomes = payload["outcomes"]
    if not isinstance(raw_outcomes, list) or len(raw_outcomes) > MAX_OBSERVED_SERVICES:
        raise PlanError("reconcile report outcomes exceed bounds")
    for item in raw_outcomes:
        canonical(item, output=True)
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > MAX_PLAN_BYTES:
        raise PlanError("reconcile report exceeds byte limit")
    return raw


@dataclass(frozen=True)
class ReconcileReport:
    """Structured report emitted by ReconcileEngine.reconcile."""

    status: str
    fleet_name: str
    release_id: str
    source_revision: str
    candidate_digest: str
    dry_run: bool
    admission_status: str
    host_states: dict[str, str]
    outcomes: tuple[ServiceReconcileOutcome, ...]
    last_known_good: dict[str, dict[str, Any]]
    release_sha256: str = ""
    release_floor_sha256: str | None = None
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": RECONCILE_REPORT_SCHEMA, "version": RECONCILE_REPORT_VERSION,
            "status": self.status, "fleet_name": self.fleet_name,
            "release_id": self.release_id, "release_sha256": self.release_sha256,
            "release_floor_sha256": self.release_floor_sha256, "source_revision": self.source_revision,
            "candidate_digest": self.candidate_digest, "dry_run": self.dry_run,
            "admission_status": self.admission_status, "host_states": dict(sorted(self.host_states.items())),
            "outcomes": [item.as_dict() for item in self.outcomes],
            "last_known_good": copy.deepcopy(self.last_known_good), "reason": self.reason,
        }
        payload["canonical_digest"] = hashlib.sha256(_canonical_reconcile_report(payload)).hexdigest()
        _canonical_reconcile_report(payload)
        return payload


def check_release_floor(
    state: ReconcileState,
    verified_release: VerifiedSuiteRelease,
    *,
    source_revision: str,
    rollback_approval: Mapping[str, object] | None,
    trusted_approver_keys: Mapping[str, str | bytes],
) -> bool:
    """Enforce persisted monotonic release floor; return True if this is an approved rollback."""
    floor = state.release_floor
    if floor is None or verified_release.document_sha256 == floor.suite_release_sha256:
        return False
    high_water = floor.effective_high_water_published_at
    is_downgrade = (
        verified_release.published_at < high_water
        or verified_release.published_at < floor.published_at
        or (
            verified_release.published_at == high_water
            and verified_release.document_sha256 != floor.suite_release_sha256
        )
        or (
            verified_release.published_at == floor.published_at
            and verified_release.document_sha256 != floor.suite_release_sha256
        )
        or verified_release.document_sha256 in floor.superseded_release_sha256s
    )
    if not is_downgrade:
        return False
    if rollback_approval is None:
        raise PlanError(
            "release downgrade/rollback rejected by persisted release_floor; "
            "signed rollback approval bound to (from_release_sha256, to_release_sha256) is required"
        )
    verify_signed_rollback_approval(
        rollback_approval,
        trusted_approver_keys=trusted_approver_keys,
        expected_from_release_sha256=floor.suite_release_sha256,
        expected_to_release_sha256=verified_release.document_sha256,
        expected_source_revision=source_revision,
    )
    return True


def _bounded_superseded(
    prior: ReleaseFloor, *, new_sha: str, new_published_at: int
) -> tuple[tuple[str, ...], dict[str, int]]:
    """Retain at most MAX_ITEMS superseded digests, evicting older-than-floor timestamps first."""
    timestamps = dict(prior.superseded_published_at)
    ordered = [
        sha for sha in prior.superseded_release_sha256s
        if sha != new_sha and sha != prior.suite_release_sha256
    ]
    ordered.append(prior.suite_release_sha256)
    timestamps[prior.suite_release_sha256] = prior.published_at
    timestamps.pop(new_sha, None)
    if len(ordered) > MAX_ITEMS:
        older = [sha for sha in ordered if timestamps.get(sha, -1) < new_published_at]
        at_or_newer = [sha for sha in ordered if timestamps.get(sha, -1) >= new_published_at]
        keep_older = max(0, MAX_ITEMS - len(at_or_newer))
        ordered = (older[-keep_older:] if keep_older else []) + at_or_newer[-MAX_ITEMS:]
    pruned_ts = {sha: timestamps[sha] for sha in ordered if sha in timestamps}
    return tuple(ordered), pruned_ts


def advance_release_floor_metadata(
    state: ReconcileState,
    *,
    release_id: str,
    suite_release_sha256: str,
    published_at: int,
    git_commit: str,
    approved_rollback: bool,
) -> bool:
    """Update monotonic release floor in state; returns True when state changed."""
    floor = state.release_floor
    if floor is None:
        superseded: tuple[str, ...] = ()
        superseded_ts: dict[str, int] = {}
        new_high_water = published_at
    elif floor.suite_release_sha256 == suite_release_sha256:
        return False
    elif approved_rollback:
        superseded, superseded_ts = _bounded_superseded(
            floor, new_sha=suite_release_sha256, new_published_at=published_at
        )
        new_high_water = max(floor.effective_high_water_published_at, published_at)
    else:
        high_water = floor.effective_high_water_published_at
        if (
            published_at <= high_water
            or published_at < floor.published_at
            or suite_release_sha256 in floor.superseded_release_sha256s
        ):
            return False
        superseded, superseded_ts = _bounded_superseded(
            floor, new_sha=suite_release_sha256, new_published_at=published_at
        )
        new_high_water = max(high_water, published_at)
    state.release_floor = ReleaseFloor(
        release_id=release_id,
        suite_release_sha256=suite_release_sha256,
        published_at=published_at,
        git_commit=git_commit,
        superseded_release_sha256s=superseded,
        superseded_published_at=superseded_ts,
        high_water_published_at=new_high_water,
    )
    return True


def advance_release_floor(
    state: ReconcileState,
    verified_release: VerifiedSuiteRelease,
    *,
    approved_rollback: bool,
) -> bool:
    """Update monotonic release floor from a verified suite release."""
    return advance_release_floor_metadata(
        state,
        release_id=verified_release.release_id,
        suite_release_sha256=verified_release.document_sha256,
        published_at=verified_release.published_at,
        git_commit=verified_release.git_commit,
        approved_rollback=approved_rollback,
    )


def advance_release_floor_from_checkpoint(
    state: ReconcileState, cp: CutoverCheckpoint, *,
    verified_release: VerifiedSuiteRelease | None = None, approved_rollback: bool = False,
) -> bool:
    """Advance release floor using either the matching release or the checkpoint's verified metadata."""
    if verified_release is not None and cp.suite_release_sha256 == verified_release.document_sha256:
        return advance_release_floor(state, verified_release, approved_rollback=approved_rollback)
    if (
        cp.suite_release_sha256 and cp.suite_release_id
        and cp.suite_release_published_at is not None and cp.suite_release_git_commit
    ):
        return advance_release_floor_metadata(
            state, release_id=cp.suite_release_id,
            suite_release_sha256=cp.suite_release_sha256,
            published_at=cp.suite_release_published_at,
            git_commit=cp.suite_release_git_commit, approved_rollback=False,
        )
    return False


__all__ = [
    "CUTOVER_PHASES", "EXPLICIT_APPROVALS_SCHEMA", "EXPLICIT_APPROVALS_VERSION",
    "MAX_OBSERVED_SERVICES", "MAX_PENDING_RETIREMENTS", "RECONCILE_REPORT_SCHEMA", "RECONCILE_REPORT_VERSION",
    "RECONCILE_STATE_SCHEMA", "RECONCILE_STATE_VERSION", "ROLLBACK_APPROVAL_SCHEMA",
    "ROLLBACK_APPROVAL_VERSION",
    "AdmissionTransitionResult", "CandidateRouteSpec", "CutoverCheckpoint",
    "GatewayRouteAdapter", "HostProbeAdapter", "KomodoConvergeError",
    "KomodoConvergeRequest", "KomodoConvergeResult", "KomodoConvergenceAdapter",
    "KomodoTimeoutError", "LastKnownGood", "LiveGatewayRouteState", "LiveKomodoState",
    "PendingRetirement", "ReadinessCheckResult", "ReconcileReport", "ReconcileState",
    "ReleaseFloor", "ServiceReconcileOutcome", "admit_manifest_transition",
    "advance_release_floor", "advance_release_floor_from_checkpoint",
    "advance_release_floor_metadata", "check_release_floor",
]
