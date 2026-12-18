"""Concrete Gateway/Komodo adapter wiring constructors and fail-closed CLI reconcile runner."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from .admission_policy import load_or_compile_manifest
from .node_journal import NodeJournal
from .planning import MAX_BYTES, PlanError
from .reconciler import reconcile_fleet
from .reconciler_approvals import load_git_anchored_manifest
from .reconciler_models import (
    CandidateRouteSpec,
    GatewayRouteAdapter,
    HostProbeAdapter,
    KomodoConvergenceAdapter,
    KomodoConvergeRequest,
    KomodoConvergeResult,
    LiveGatewayRouteState,
    LiveKomodoState,
    ReadinessCheckResult,
    ReconcileState,
)
from .suite_release import load_trusted_public_keys

__all__ = [
    "GatewayControlPlaneAdapter",
    "KomodoWorkloadReconcileAdapter",
    "ReconcileAdapterBundle",
    "bind_reconcile_adapters",
    "make_journal_factory",
    "run_cli_reconcile",
]


class GatewayControlPlaneAdapter:
    """Explicitly bound GatewayRouteAdapter wiring production Gateway control-plane owners.

    Bind concrete owner callbacks at construction time via this constructor or ``from_owner()``.
    Unbound/inert stubs are refused at construction time.
    """

    def __init__(
        self,
        *,
        stage_candidate_route: Callable[[CandidateRouteSpec], str],
        flip_serving_route: Callable[..., str],
        drain_and_fence_predecessor: Callable[..., None],
        remove_candidate_route: Callable[..., None],
        unroute_service: Callable[..., None],
        inspect_serving_route: Callable[..., LiveGatewayRouteState],
        inspect_candidate_route: Callable[..., str | None] | None = None,
        remove_candidate_route_by_staging_key: Callable[..., None] | None = None,
    ) -> None:
        for name, fn in (
            ("stage_candidate_route", stage_candidate_route),
            ("flip_serving_route", flip_serving_route),
            ("drain_and_fence_predecessor", drain_and_fence_predecessor),
            ("remove_candidate_route", remove_candidate_route),
            ("unroute_service", unroute_service),
            ("inspect_serving_route", inspect_serving_route),
        ):
            if not callable(fn):
                raise PlanError(f"GatewayControlPlaneAdapter requires callable {name}")
        if inspect_candidate_route is not None and not callable(inspect_candidate_route):
            raise PlanError("GatewayControlPlaneAdapter inspect_candidate_route must be callable")
        if (
            remove_candidate_route_by_staging_key is not None
            and not callable(remove_candidate_route_by_staging_key)
        ):
            raise PlanError(
                "GatewayControlPlaneAdapter remove_candidate_route_by_staging_key must be callable"
            )
        self._stage_candidate_route = stage_candidate_route
        self._flip_serving_route = flip_serving_route
        self._drain_and_fence_predecessor = drain_and_fence_predecessor
        self._remove_candidate_route = remove_candidate_route
        self._unroute_service = unroute_service
        self._inspect_serving_route = inspect_serving_route
        self._inspect_candidate_route = inspect_candidate_route
        self._remove_candidate_route_by_staging_key = remove_candidate_route_by_staging_key

    @classmethod
    def from_owner(cls, owner: GatewayRouteAdapter) -> GatewayControlPlaneAdapter:
        inspect_cand = getattr(owner, "inspect_candidate_route", None)
        inspect_supported = callable(inspect_cand) and bool(
            getattr(owner, "supports_staging_key_lookup", True)
        )
        remove_by_key = getattr(owner, "remove_candidate_route_by_staging_key", None)
        remove_supported = callable(remove_by_key) and bool(
            getattr(owner, "supports_remove_by_staging_key", True)
        )
        return cls(
            stage_candidate_route=owner.stage_candidate_route,
            flip_serving_route=owner.flip_serving_route,
            drain_and_fence_predecessor=owner.drain_and_fence_predecessor,
            remove_candidate_route=owner.remove_candidate_route,
            unroute_service=owner.unroute_service,
            inspect_serving_route=owner.inspect_serving_route,
            inspect_candidate_route=(
                cast(Callable[..., str | None], inspect_cand) if inspect_supported else None
            ),
            remove_candidate_route_by_staging_key=(
                cast(Callable[..., None], remove_by_key) if remove_supported else None
            ),
        )

    @property
    def supports_staging_key_lookup(self) -> bool:
        return self._inspect_candidate_route is not None

    @property
    def supports_remove_by_staging_key(self) -> bool:
        return self._remove_candidate_route_by_staging_key is not None

    def inspect_candidate_route(self, service_name: str, *, staging_key: str) -> str | None:
        if self._inspect_candidate_route is None:
            raise PlanError("Gateway owner does not support staging-key route lookup")
        return self._inspect_candidate_route(service_name, staging_key=staging_key)

    def remove_candidate_route_by_staging_key(self, service_name: str, *, staging_key: str) -> None:
        if self._remove_candidate_route_by_staging_key is None:
            raise PlanError("Gateway owner does not support remove_candidate_route_by_staging_key")
        self._remove_candidate_route_by_staging_key(service_name, staging_key=staging_key)

    def stage_candidate_route(self, spec: CandidateRouteSpec) -> str:
        if not spec.candidate_only:
            raise PlanError("GatewayControlPlaneAdapter requires candidate_only=True in Step A")
        return self._stage_candidate_route(spec)

    def flip_serving_route(
        self,
        service_name: str,
        *,
        candidate_route_id: str,
        generation: int,
        slot: str,
        path_prefix: str,
    ) -> str:
        return self._flip_serving_route(
            service_name,
            candidate_route_id=candidate_route_id,
            generation=generation,
            slot=slot,
            path_prefix=path_prefix,
        )

    def drain_and_fence_predecessor(
        self,
        service_name: str,
        *,
        predecessor_generation: int | None,
        active_generation: int,
    ) -> None:
        self._drain_and_fence_predecessor(
            service_name,
            predecessor_generation=predecessor_generation,
            active_generation=active_generation,
        )

    def remove_candidate_route(self, service_name: str, *, candidate_route_id: str) -> None:
        self._remove_candidate_route(service_name, candidate_route_id=candidate_route_id)

    def unroute_service(
        self,
        service_name: str,
        *,
        slot: str | None,
        path_prefix: str | None,
    ) -> None:
        self._unroute_service(service_name, slot=slot, path_prefix=path_prefix)

    def inspect_serving_route(
        self,
        service_name: str,
        *,
        slot: str | None = None,
        path_prefix: str | None = None,
    ) -> LiveGatewayRouteState:
        return self._inspect_serving_route(service_name, slot=slot, path_prefix=path_prefix)


class KomodoWorkloadReconcileAdapter:
    """Explicitly bound KomodoConvergenceAdapter enforcing auto-update off and volume preservation.

    Bind concrete Komodo workload owner callbacks via this constructor or ``from_owner()``.
    """

    def __init__(
        self,
        *,
        inspect_resource: Callable[..., LiveKomodoState],
        converge_stack: Callable[[KomodoConvergeRequest], KomodoConvergeResult],
        verify_candidate_readiness: Callable[..., ReadinessCheckResult],
        stop_service: Callable[..., None],
    ) -> None:
        for name, fn in (
            ("inspect_resource", inspect_resource),
            ("converge_stack", converge_stack),
            ("verify_candidate_readiness", verify_candidate_readiness),
            ("stop_service", stop_service),
        ):
            if not callable(fn):
                raise PlanError(f"KomodoWorkloadReconcileAdapter requires callable {name}")
        self._inspect_resource = inspect_resource
        self._converge_stack = converge_stack
        self._verify_candidate_readiness = verify_candidate_readiness
        self._stop_service = stop_service

    @classmethod
    def from_owner(cls, owner: KomodoConvergenceAdapter) -> KomodoWorkloadReconcileAdapter:
        return cls(
            inspect_resource=owner.inspect_resource,
            converge_stack=owner.converge_stack,
            verify_candidate_readiness=owner.verify_candidate_readiness,
            stop_service=owner.stop_service,
        )

    def inspect_resource(
        self,
        resource: str,
        *,
        machine: str,
        service_name: str,
        workload_id: str | None = None,
    ) -> LiveKomodoState:
        return self._inspect_resource(
            resource, machine=machine, service_name=service_name, workload_id=workload_id
        )

    def converge_stack(self, request: KomodoConvergeRequest) -> KomodoConvergeResult:
        if not request.disable_auto_update:
            raise PlanError("KomodoWorkloadReconcileAdapter refuses requests with auto-update enabled")
        result = self._converge_stack(request)
        if not result.auto_update_disabled:
            raise PlanError("Komodo owner did not confirm auto_update_disabled=True")
        return result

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
        return self._verify_candidate_readiness(
            service_name,
            machine=machine,
            resource=resource,
            stack_id=stack_id,
            expected_image=expected_image,
            expected_state_schema=expected_state_schema,
            compatible_from=compatible_from,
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
        if not preserve_volumes:
            raise PlanError("KomodoWorkloadReconcileAdapter enforces preserve_volumes=True")
        self._stop_service(
            service_name,
            machine=machine,
            resource=resource,
            preserve_volumes=True,
            workload_id=workload_id,
            stack_id=stack_id,
        )


@dataclass(frozen=True)
class ReconcileAdapterBundle:
    """Explicit live control-plane wiring bundle supplied by a production controller host."""

    gateway: GatewayRouteAdapter
    komodo: KomodoConvergenceAdapter
    journal_factory: Callable[[str], NodeJournal]
    host_probe: HostProbeAdapter | None = None
    state_path: Path | None = None
    authority: str = "fleet-controller"


def make_journal_factory(
    journal_dir: Path,
    *,
    authority: str = "fleet-controller",
    installation: str = "controller",
) -> Callable[[str], NodeJournal]:
    """Create a per-machine NodeJournal factory rooted under journal_dir."""
    root = Path(journal_dir).resolve()

    def _open(machine: str) -> NodeJournal:
        root.mkdir(parents=True, exist_ok=True)
        return NodeJournal(
            root / f"{machine}.sqlite3",
            authority=authority,
            installation=installation,
            target=machine,
        )

    cast(Any, _open).journal_dir = root
    cast(Any, _open).authority = authority
    return _open


def bind_reconcile_adapters(
    *,
    gateway: GatewayRouteAdapter,
    komodo: KomodoConvergenceAdapter,
    journal_dir: Path,
    host_probe: HostProbeAdapter | None = None,
    state_path: Path | None = None,
    authority: str = "fleet-controller",
    installation: str = "controller",
) -> ReconcileAdapterBundle:
    """Validate and bind production Gateway, Komodo, and NodeJournal adapters."""
    wrapped_gw = GatewayControlPlaneAdapter.from_owner(gateway)
    wrapped_komodo = KomodoWorkloadReconcileAdapter.from_owner(komodo)
    resolved_state = state_path if state_path is not None else Path(journal_dir) / "controller-state.json"
    return ReconcileAdapterBundle(
        gateway=wrapped_gw,
        komodo=wrapped_komodo,
        journal_factory=make_journal_factory(
            journal_dir, authority=authority, installation=installation
        ),
        host_probe=host_probe,
        state_path=resolved_state,
        authority=authority,
    )


def _read_raw_manifest(path: Path, label: str) -> bytes:
    try:
        with path.open("rb") as stream:
            return stream.read(MAX_BYTES + 1)
    except OSError:
        raise PlanError(f"{label} file could not be read") from None


def _read_optional_object(
    read_json: Callable[[Path, str], object],
    path: Path | None,
    label: str,
) -> Mapping[str, object] | None:
    if path is None:
        return None
    loaded = read_json(path, label)
    if not isinstance(loaded, dict):
        raise PlanError(f"{label} document must be a JSON object")
    return cast(Mapping[str, object], loaded)


def run_cli_reconcile(
    args: Any,
    *,
    read_json: Callable[[Path, str], object],
    adapter_bundle: ReconcileAdapterBundle | None = None,
) -> dict[str, object]:
    """Execute ``fleet-manager reconcile`` cleanly in --dry-run or with explicitly bound live adapters."""
    dry_run = bool(args.dry_run)
    # Fail closed IMMEDIATELY before any partial loop or mutation when live adapters are not wired.
    if not dry_run and adapter_bundle is None:
        raise PlanError(
            "live reconcile execution requires explicitly wired GatewayControlPlaneAdapter and "
            "KomodoWorkloadReconcileAdapter (pass --dry-run to plan without mutations or bind "
            "live control-plane owners via bind_reconcile_adapters())"
        )

    source_rev: str | None = args.manifest_revision or args.source_revision
    if source_rev is None:
        raise PlanError(
            "--manifest-revision (or --source-revision) is required; "
            "never substitute suite-release git_commit for the reviewed knowledge-repo revision"
        )

    if args.manifest_repo is not None:
        if not args.manifest_path:
            raise PlanError("--manifest-path is required when --manifest-repo is supplied")
        raw_manifest, resolved_rev = load_git_anchored_manifest(
            args.manifest_repo,
            revision=source_rev,
            manifest_path=args.manifest_path,
        )
        source_rev = resolved_rev
        candidate_doc = load_or_compile_manifest(raw_manifest)
    else:
        if args.manifest is None:
            raise PlanError("--manifest (or --manifest-repo with --manifest-path) is required")
        candidate_doc = load_or_compile_manifest(_read_raw_manifest(args.manifest, "manifest"))

    previous_doc = (
        load_or_compile_manifest(_read_raw_manifest(args.previous, "previous"))
        if args.previous is not None
        else None
    )
    release_doc = read_json(args.release, "release")
    lock_doc = read_json(args.lock, "lock")
    trusted_keys = load_trusted_public_keys(args.pubkey)
    approver_keys = (
        load_trusted_public_keys(args.approver_pubkey)
        if args.approver_pubkey is not None
        else trusted_keys
    )
    approvals_doc = _read_optional_object(read_json, args.approvals, "approvals")
    rollback_doc = _read_optional_object(read_json, args.rollback_approval, "rollback-approval")
    override_doc = _read_optional_object(read_json, args.override_compat, "override-compat")

    state_file: Path | None = args.state_file
    if state_file is None and adapter_bundle is not None:
        state_file = adapter_bundle.state_path
    elif state_file is None and args.journal is not None:
        state_file = Path(args.journal) / "controller-state.json"

    loaded_state = (
        ReconcileState.load(state_file) if dry_run and state_file is not None else None
    )
    report = reconcile_fleet(
        candidate_manifest=candidate_doc,
        previous_manifest=previous_doc,
        suite_release=release_doc,
        suite_release_lock=lock_doc,
        trusted_public_keys=trusted_keys,
        trusted_approver_keys=approver_keys,
        source_revision=source_rev,
        source_dirty=bool(args.dirty),
        explicit_approvals=approvals_doc,
        rollback_approval=rollback_doc,
        override_compatibility=override_doc,
        gateway=adapter_bundle.gateway if adapter_bundle is not None else None,
        komodo=adapter_bundle.komodo if adapter_bundle is not None else None,
        journal_factory=adapter_bundle.journal_factory if adapter_bundle is not None else None,
        host_probe=adapter_bundle.host_probe if adapter_bundle is not None else None,
        state=loaded_state,
        state_path=None if dry_run else state_file,
        authority=adapter_bundle.authority if adapter_bundle is not None else "fleet-controller",
        dry_run=dry_run,
    )
    return cast(dict[str, object], report.as_dict())
