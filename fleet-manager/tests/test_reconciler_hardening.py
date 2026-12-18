"""Hardening tests for signed approvals, release floor, timeout custody, cutover resume, deletion & preflight."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fleet_manager.manifest_compiler import compile_manifest_documents
from fleet_manager.node_journal import NodeJournal
from fleet_manager.planning import MAX_ITEMS, PlanError
from fleet_manager.reconciler import (
    CandidateRouteSpec,
    CutoverCheckpoint,
    KomodoConvergeError,
    KomodoTimeoutError,
    LastKnownGood,
    LiveGatewayRouteState,
    LiveKomodoState,
    OverrideCompatibilityEvidence,
    ReadinessCheckResult,
    ReconcileEngine,
    ReconcileState,
    ReleaseFloor,
    sign_explicit_approval,
    sign_rollback_approval,
)
from fleet_manager.reconciler_adapters import (
    GatewayControlPlaneAdapter,
    KomodoWorkloadReconcileAdapter,
    bind_reconcile_adapters,
    run_cli_reconcile,
)
from fleet_manager.reconciler_models import advance_release_floor_metadata, check_release_floor
from fleet_manager.suite_release import VerifiedSuiteRelease
from fleet_manager.reconciler_approvals import load_git_anchored_manifest
from _reconciler_fakes import (
    REV_1,
    REV_2,
    FakeGatewayAdapter,
    FakeHostProbe,
    FakeKomodoAdapter,
    admitted_state as _admitted_state,
    fleet_docs as _fleet_docs,
    journal_factory as _journal_factory,
    make_release as _make_release,
    seed_admitted_state as _seed_admitted_state,
    service_doc as _service_doc,
)


def test_signed_approval_binding_rejects_mismatched_previous_or_candidate_digest(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    elevated_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    gateway={"slot": "chat-main", "pathPrefix": "/chat", "externalExposure": True},
                )
            ],
        )
    )
    events: list[str] = []
    engine = ReconcileEngine(
        gateway=FakeGatewayAdapter(events),
        komodo=FakeKomodoAdapter(events, journal_dir=tmp_path),
        journal_factory=_journal_factory(tmp_path),
        state=_admitted_state(prev_manifest),
        state_path=tmp_path / "controller-state.json",
    )

    # Approval signed for WRONG previous_digest fails closed!
    wrong_prev = sign_explicit_approval(
        previous_digest="a" * 64,
        candidate_digest=str(elevated_manifest["canonical_digest"]),
        source_revision=REV_2,
        approved_items=[
            {
                "kind": "ServiceDeployment",
                "name": "chat",
                "action": "added",
                "reasons": ["new_external_exposure"],
            }
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    with pytest.raises(PlanError, match="previous_digest"):
        engine.reconcile(
            previous_manifest=prev_manifest,
            candidate_manifest=elevated_manifest,
            suite_release=rel_v2,
            suite_release_lock=lock_v2,
            trusted_public_keys=trusted,
            source_revision=REV_2,
            explicit_approvals=wrong_prev,
        )
    assert events == []
    assert rel_v1["release_id"] == "v2026.12.1"


def test_persisted_release_floor_blocks_downgrade_until_signed_rollback_approval(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)

    # Converge on v2 -> persists release_floor at v2 sha256
    _seed_admitted_state(state_path, m_v1)
    engine_v2 = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    rep_v2 = engine_v2.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_v2.status == "converged"
    assert rep_v2.release_floor_sha256 == lock_v2["suite_release_sha256"]

    # Reload fresh engine from persisted state -> unapproved downgrade to v1 is REJECTED!
    events.clear()
    engine_down = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    with pytest.raises(PlanError, match="release_floor"):
        engine_down.reconcile(
            previous_manifest=m_v2,
            candidate_manifest=m_v1,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert events == []

    # Wrong from_release_sha256 in rollback approval is REJECTED!
    bad_rollback = sign_rollback_approval(
        from_release_sha256="b" * 64,
        to_release_sha256=str(lock_v1["suite_release_sha256"]),
        source_revision=REV_2,
        reason="emergency rollback",
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    with pytest.raises(PlanError, match="from_release_sha256"):
        engine_down.reconcile(
            previous_manifest=m_v2,
            candidate_manifest=m_v1,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
            rollback_approval=bad_rollback,
        )
    assert events == []

    # Properly signed rollback approval bound to (v2_sha -> v1_sha) succeeds!
    good_rollback = sign_rollback_approval(
        from_release_sha256=str(lock_v2["suite_release_sha256"]),
        to_release_sha256=str(lock_v1["suite_release_sha256"]),
        source_revision=REV_2,
        reason="revert regression in chat",
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    rep_down = engine_down.reconcile(
        previous_manifest=m_v2,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        rollback_approval=good_rollback,
    )
    assert rep_down.status == "converged"
    assert rep_down.release_floor_sha256 == lock_v1["suite_release_sha256"]


def test_timeout_recovery_keeps_fence_unknown_on_inconclusive_live_readback(tmp_path: Path) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    komodo.timeout_services.add("chat")

    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=_admitted_state(prev_manifest),
        state_path=tmp_path / "controller-state.json",
    )
    rep_1 = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_1.outcomes[0].status == "komodo_timeout"
    req = komodo.converge_requests[0]

    # Case A: Live Komodo exists & healthy, but auto_update_enabled=True (mismatch!) -> MUST stay UNKNOWN!
    komodo.live_state[req.workload_id] = LiveKomodoState(
        exists=True,
        stack_id="stack-chat-gen-1-slot-a",
        workload_id=req.workload_id,
        operation_id=req.operation_id,
        deployment_digest=req.deployment_digest,
        running_image=req.image,
        running_image_digest=req.image_digest,
        generation=1,
        auto_update_enabled=True,
        healthy=True,
    )
    events.clear()
    rep_bad_auto = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_bad_auto.outcomes[0].status == "recovery_pending"
    assert "inconclusive" in (rep_bad_auto.outcomes[0].reason or "")
    assert events == ["komodo.inspect:chat"]

    # Case B: Missing/wrong deployment_digest -> MUST stay UNKNOWN!
    komodo.live_state[req.workload_id] = LiveKomodoState(
        exists=True,
        stack_id="stack-chat-gen-1-slot-a",
        workload_id=req.workload_id,
        operation_id=req.operation_id,
        deployment_digest="wrong-digest",
        running_image=req.image,
        running_image_digest=req.image_digest,
        generation=1,
        auto_update_enabled=False,
        healthy=True,
    )
    events.clear()
    rep_bad_digest = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_bad_digest.outcomes[0].status == "recovery_pending"
    assert events == ["komodo.inspect:chat"]

    # Verify NodeJournal STILL holds UNKNOWN!
    journal = NodeJournal(
        tmp_path / "cde-1.sqlite3",
        authority="fleet-controller",
        installation="controller",
        target="cde-1",
        existing_only=True,
    )
    receipt = cast(Any, journal).inspect_named_external(resource="cde-1.chat-stack")
    assert receipt is not None and receipt.to_dict()["status"] == "unknown"

    # Case C: Non-authoritative absent readback -> MUST stay UNKNOWN!
    komodo.live_state[req.workload_id] = LiveKomodoState(
        exists=False, readback_authoritative=False
    )
    events.clear()
    rep_unauth = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_unauth.outcomes[0].status == "recovery_pending"
    assert events == ["komodo.inspect:chat"]

    # Case D: Full exact match across ALL attributes -> settles succeeded and advances cleanly!
    komodo.live_state[req.workload_id] = LiveKomodoState(
        exists=True,
        stack_id="stack-chat-gen-1-slot-a",
        workload_id=req.workload_id,
        operation_id=req.operation_id,
        deployment_digest=req.deployment_digest,
        running_image=req.image,
        running_image_digest=req.image_digest,
        generation=1,
        auto_update_enabled=False,
        healthy=True,
        result_ref="res-chat-g1",
    )
    events.clear()
    rep_ok = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_ok.status == "converged"
    assert rep_ok.outcomes[0].recovered_from_unknown is True
    assert rel_v1["release_id"] == "v2026.12.1"


def test_idempotent_noop_and_crash_after_flip_resume(tmp_path: Path) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    _seed_admitted_state(state_path, prev_manifest)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )

    rep_1 = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_1.status == "converged"

    # 1. Idempotent no-op: live read-only observation only (zero mutating calls, zero new gen)!
    events.clear()
    rep_noop = engine.reconcile(
        previous_manifest=cand_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_noop.status == "converged"
    assert rep_noop.outcomes[0].action == "noop"
    assert rep_noop.outcomes[0].status == "up_to_date"
    assert rep_noop.outcomes[0].generation == 1
    assert events == ["komodo.inspect:chat", "gateway.inspect_serving:chat"]

    # 2. Crash-after-flip resume: persist flipped_serving checkpoint -> fresh engine resumes at drain!
    lkg_chat = engine.state.last_known_good["chat"]
    crashed_state = _admitted_state(
        prev_manifest,
        last_known_good={
            "chat": LastKnownGood(
                service_name="chat",
                machine="cde-1",
                generation=1,
                image=rel_v1["services"]["services/chat"]["image"],
                stack_id="stack-chat-gen-1-slot-a",
                workload_id="chat-gen-1-slot-a",
                serving_route_id="serving-chat-g1",
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
            )
        },
        active_cutovers={
            "chat": CutoverCheckpoint(
                service_name="chat",
                phase="flipped_serving",
                machine="cde-1",
                generation=2,
                candidate_workload_id="chat-gen-2-slot-b",
                candidate_route_id="cand-chat-2",
                candidate_stack_id="stack-chat-gen-2-slot-b",
                serving_route_id="serving-chat-g2",
                image=rel_v2["services"]["services/chat"]["image"],
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
                compatible_from=1,
                desired_digest=lkg_chat.deployment_digest,
                suite_release_sha256=str(lock_v2["suite_release_sha256"]),
                predecessor_generation=1,
                predecessor_machine="cde-1",
                predecessor_workload_id="chat-gen-1-slot-a",
                predecessor_stack_id="stack-chat-gen-1-slot-a",
            )
        },
    )
    crash_dir = tmp_path / "crash-resume"
    crash_dir.mkdir()
    crash_state_path = crash_dir / "crashed-state.json"
    crashed_state.save(crash_state_path)
    gw.serving_routes["chat"] = ("serving-chat-g2", 2)
    gw.serving_route_meta["chat"] = {
        "serving_route_id": "serving-chat-g2",
        "generation": 2,
        "workload_id": "chat-gen-2-slot-b",
        "slot": "chat-slot",
        "path_prefix": "/chat",
        "external_exposure": None,
    }

    events.clear()
    resumed_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(crash_dir),
        state_path=crash_state_path,
    )
    rep_resumed = resumed_engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_resumed.status == "converged"
    assert rep_resumed.outcomes[0].resumed_from_phase == "flipped_serving"
    assert rep_resumed.outcomes[0].generation == 2
    assert rep_resumed.outcomes[0].workload_id == "chat-gen-2-slot-b"
    # Resumed directly at ownership pre-check + drain + post-drain ownership check + predecessor stop
    # (NO re-stage, NO re-converge, NO duplicate flip!)
    assert events == [
        "gateway.inspect_serving:chat",
        "gateway.drain_fence:chat:prev=1->g2",
        "gateway.inspect_serving:chat",
        "komodo.stop:chat:chat-gen-1-slot-a:preserve_volumes=True",
    ]
    assert "chat" not in resumed_engine.state.active_cutovers
    assert resumed_engine.state.last_known_good["chat"].workload_id == "chat-gen-2-slot-b"


def test_deletion_retires_observed_lkg_after_failed_move_and_fences_via_journal(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)

    # previous_manifest claimed chat moved to cde-2, but observed LKG is ACTUALLY serving on cde-1!
    prev_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-2")],
        )
    )
    empty_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v2["suite_release_sha256"], services=[])
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    state = _admitted_state(
        prev_manifest,
        last_known_good={
            "chat": LastKnownGood(
                service_name="chat",
                machine="cde-1",
                generation=1,
                image=rel_v1["services"]["services/chat"]["image"],
                stack_id="stack-chat-gen-1-slot-a",
                workload_id="chat-gen-1-slot-a",
                serving_route_id="serving-chat-g1",
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
            )
        },
        active_cutovers={
            "chat": CutoverCheckpoint(
                service_name="chat",
                phase="staged_candidate",
                machine="cde-2",
                generation=2,
                candidate_workload_id="chat-gen-2-slot-b",
                candidate_route_id="cand-chat-2",
                image=rel_v2["services"]["services/chat"]["image"],
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
                compatible_from=1,
                desired_digest="d" * 64,
                suite_release_sha256=str(lock_v2["suite_release_sha256"]),
            )
        },
    )
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=state,
        state_path=tmp_path / "controller-state.json",
    )
    rep = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=empty_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep.status == "converged"
    assert rep.outcomes[0].status == "stopped_and_unrouted"
    # BOTH observed serving workload on cde-1 AND candidate on cde-2 were retired!
    assert ("chat", "cde-1", "chat-gen-1-slot-a", True) in komodo.stopped_services
    assert ("chat", "cde-2", "chat-gen-2-slot-b", True) in komodo.stopped_services
    assert ("chat", "cand-chat-2") in gw.removed_candidates
    assert gw.unrouted == ["chat"]
    # Both machine NodeJournals recorded fenced deletion intents!
    j1 = NodeJournal(
        tmp_path / "cde-1.sqlite3",
        authority="fleet-controller",
        installation="controller",
        target="cde-1",
        existing_only=True,
    )
    rec1 = cast(Any, j1).inspect_named_external(resource="cde-1.chat-stack")
    assert rec1 is not None and rec1.to_dict()["status"] == "succeeded"


def test_preflight_runs_before_deletions_and_enforces_digest_bound_override_compat(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)

    override_digest = "sha256:" + "9" * 64
    override_image = f"ghcr.io/copilot-extensions/agent-dispatch-service@{override_digest}"

    prev_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    # Candidate deletes `chat` AND adds `dispatch` with explicit image override
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc(
                    "dispatch",
                    service_ref="services/dispatch",
                    machine="cde-1",
                    image=override_image,
                )
            ],
        )
    )
    approval = sign_explicit_approval(
        previous_digest=str(prev_manifest["canonical_digest"]),
        candidate_digest=str(cand_manifest["canonical_digest"]),
        source_revision=REV_2,
        approved_items=[
            {
                "kind": "ServiceDeployment",
                "name": "dispatch",
                "action": "added",
                "reasons": ["unapproved_image_override"],
            }
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    state = _admitted_state(
        prev_manifest,
        last_known_good={
            "chat": LastKnownGood(
                service_name="chat",
                machine="cde-1",
                generation=1,
                image=rel_v1["services"]["services/chat"]["image"],
                stack_id="stack-chat-gen-1-slot-a",
                workload_id="chat-gen-1-slot-a",
                serving_route_id="serving-chat-g1",
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
            )
        },
    )
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=state,
        state_path=tmp_path / "controller-state.json",
    )

    # Without digest-bound compatibility evidence for exact override @sha256, FAILS BEFORE deleting chat!
    with pytest.raises(PlanError, match="digest-bound state compatibility"):
        engine.reconcile(
            previous_manifest=prev_manifest,
            candidate_manifest=cand_manifest,
            suite_release=rel_v2,
            suite_release_lock=lock_v2,
            trusted_public_keys=trusted,
            source_revision=REV_2,
            explicit_approvals=approval,
        )
    assert events == []
    assert "chat" in state.last_known_good

    # With exact digest-bound OverrideCompatibilityEvidence, preflight passes and uses schema v3!
    rep = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        explicit_approvals=approval,
        override_compatibility={
            override_digest: OverrideCompatibilityEvidence(
                image_digest=override_digest,
                state_schema_version=3,
                compatible_from=2,
                service_ref="services/dispatch",
            )
        },
    )
    assert rep.status == "converged"
    assert state.last_known_good["dispatch"].state_schema_version == 3
    assert "chat" not in state.last_known_good


def test_adapter_wiring_constructors_and_git_anchored_manifest_loader(tmp_path: Path) -> None:
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)

    # ReconcileEngine without live adapters fails closed on dry_run=False before any call
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    bare_engine = ReconcileEngine()
    with pytest.raises(PlanError, match="explicitly wired"):
        bare_engine.reconcile(
            previous_manifest=manifest,
            candidate_manifest=manifest,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_1,
            dry_run=False,
        )

    # bind_reconcile_adapters wraps real owners cleanly
    bundle = bind_reconcile_adapters(gateway=gw, komodo=komodo, journal_dir=tmp_path)
    assert isinstance(bundle.gateway, GatewayControlPlaneAdapter)
    assert isinstance(bundle.komodo, KomodoWorkloadReconcileAdapter)

    # Git-anchored manifest loader reads exact committed bytes from a git repo
    repo = tmp_path / "knowledge"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "fleet.json").write_text(json.dumps(manifest), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "fleet.json"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    rev = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    # Mutate working tree (uncommitted); git-anchored loader MUST still read committed bytes!
    (repo / "fleet.json").write_text("{corrupt", encoding="utf-8")
    raw_bytes, resolved_rev = load_git_anchored_manifest(
        repo, revision=rev, manifest_path="fleet.json"
    )
    assert resolved_rev == rev
    assert json.loads(raw_bytes.decode("utf-8"))["canonical_digest"] == manifest["canonical_digest"]
    assert priv and pub_b64


def test_deletion_fails_closed_when_prior_deploy_is_unresolved_unknown(tmp_path: Path) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    deploy_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    delete_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v2["suite_release_sha256"], services=[])
    )

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    komodo.timeout_services.add("chat")
    state = _admitted_state(
        prev_manifest,
        last_known_good={
            "chat": LastKnownGood(
                service_name="chat",
                machine="cde-1",
                generation=1,
                image=rel_v1["services"]["services/chat"]["image"],
                stack_id="stack-chat-gen-1-slot-a",
                workload_id="chat-gen-1-slot-a",
                serving_route_id="serving-chat-g1",
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
            )
        },
    )
    gw.serving_routes["chat"] = ("serving-chat-g1", 1)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=state,
        state_path=tmp_path / "controller-state.json",
    )
    # Pass 1: Deploy times out -> leaves UNKNOWN fence in cde-1 NodeJournal
    rep_timeout = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=deploy_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_timeout.outcomes[0].status == "komodo_timeout"

    # Simulate inconclusive live readback (still in_progress=True) -> deletion MUST fail closed!
    req = komodo.converge_requests[0]
    komodo.live_state[req.workload_id] = LiveKomodoState(
        exists=True,
        workload_id=req.workload_id,
        generation=req.generation,
        in_progress=True,
    )
    events.clear()
    rep_del = engine.reconcile(
        previous_manifest=deploy_manifest,
        candidate_manifest=delete_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_del.outcomes[0].action == "delete"
    assert rep_del.outcomes[0].status == "unknown"
    assert "prior-operation-unresolved-for-delete" in (rep_del.outcomes[0].reason or "")
    assert gw.unrouted == []
    assert komodo.stopped_services == []
    assert "chat" in state.last_known_good


def test_live_noop_detects_post_success_workload_and_route_drift_with_bounded_cache(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    now = [100.0]
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=_admitted_state(prev_manifest),
        state_path=tmp_path / "controller-state.json",
        observation_cache_ttl_seconds=30.0,
        clock=lambda: now[0],
    )
    rep_1 = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_1.status == "converged"
    assert rep_1.outcomes[0].generation == 1

    # First no-op inspects live state and populates cache
    events.clear()
    rep_obs = engine.reconcile(
        previous_manifest=cand_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_obs.outcomes[0].status == "up_to_date"
    assert events == ["komodo.inspect:chat", "gateway.inspect_serving:chat"]

    # Second no-op within TTL uses bounded cache (zero inspect calls)
    events.clear()
    now[0] = 110.0
    rep_cached = engine.reconcile(
        previous_manifest=cand_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_cached.outcomes[0].status == "up_to_date"
    assert events == []

    # Workload removed externally + TTL expires -> detects drift and repairs (gen 2)!
    komodo.live_state.clear()
    now[0] = 135.0
    events.clear()
    rep_repaired_workload = engine.reconcile(
        previous_manifest=cand_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_repaired_workload.status == "converged"
    assert rep_repaired_workload.outcomes[0].action == "converge"
    assert rep_repaired_workload.outcomes[0].generation == 2

    # Serving route removed externally -> detects route drift and repairs (gen 3)!
    gw.serving_routes.pop("chat", None)
    engine.invalidate_observation_cache("chat")
    events.clear()
    rep_repaired_route = engine.reconcile(
        previous_manifest=cand_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_repaired_route.status == "converged"
    assert rep_repaired_route.outcomes[0].action == "converge"
    assert rep_repaired_route.outcomes[0].generation == 3

    # Non-authoritative route readback must NOT report up_to_date
    gw.serving_route_overrides["chat"] = LiveGatewayRouteState(
        exists=True, readback_authoritative=False
    )
    engine.invalidate_observation_cache("chat")
    rep_unauth = engine.reconcile(
        previous_manifest=cand_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_unauth.outcomes[0].status == "unknown"
    assert rel_v1["release_id"] == "v2026.12.1"


def test_komodo_timeout_retains_candidate_and_resumes_same_generation_on_recovery(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    komodo.timeout_services.add("chat")

    _seed_admitted_state(state_path, prev_manifest)
    engine_1 = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    rep_timeout = engine_1.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_timeout.outcomes[0].status == "komodo_timeout"
    assert len(gw.removed_candidates) == 0
    assert "chat" in engine_1.state.active_cutovers
    req = komodo.converge_requests[0]

    # Timed-out Komodo call actually converged the candidate on the host!
    komodo.live_state[req.workload_id] = LiveKomodoState(
        exists=True,
        stack_id="stack-chat-gen-1-slot-a",
        workload_id=req.workload_id,
        operation_id=req.operation_id,
        deployment_digest=req.deployment_digest,
        running_image=req.image,
        running_image_digest=req.image_digest,
        generation=1,
        auto_update_enabled=False,
        healthy=True,
        readback_authoritative=True,
        result_ref="res-chat-g1",
    )

    # Pass 2 from persisted state resumes readiness & cutover on THAT EXACT generation 1 candidate!
    events.clear()
    engine_2 = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    rep_resumed = engine_2.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_resumed.status == "converged"
    assert rep_resumed.outcomes[0].generation == 1
    assert rep_resumed.outcomes[0].workload_id == req.workload_id
    assert rep_resumed.outcomes[0].recovered_from_unknown is True
    assert rep_resumed.outcomes[0].resumed_from_phase == "staged_candidate"
    # NO second converge, NO second generation, NO orphaned first workload!
    assert len(komodo.converge_requests) == 1
    assert events == [
        "komodo.inspect:chat",
        "komodo.readiness:chat",
        "gateway.flip_serving:chat:g1",
        "gateway.drain_fence:chat:prev=None->g1",
    ]
    assert rel_v1["release_id"] == "v2026.12.1"


def test_recovery_requires_authoritative_readback_and_unhealthy_candidate_rolls_back(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    komodo.timeout_services.add("chat")

    _seed_admitted_state(state_path, prev_manifest)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    rep_timeout = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_timeout.outcomes[0].status == "komodo_timeout"
    req = komodo.converge_requests[0]

    # Finding 5: Non-authoritative readback with ALL matching fields MUST stay UNKNOWN!
    komodo.live_state[req.workload_id] = LiveKomodoState(
        exists=True,
        stack_id="stack-chat-gen-1-slot-a",
        workload_id=req.workload_id,
        operation_id=req.operation_id,
        deployment_digest=req.deployment_digest,
        running_image=req.image,
        running_image_digest=req.image_digest,
        generation=1,
        auto_update_enabled=False,
        healthy=True,
        readback_authoritative=False,
    )
    events.clear()
    rep_unauth = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_unauth.outcomes[0].status == "recovery_pending"
    assert events == ["komodo.inspect:chat"]

    # Finding 6: Authoritative readback matching convergence with healthy=False MUST settle
    # convergence completion, run Step C readiness check, and cleanly tear down & unroute!
    komodo.live_state[req.workload_id] = LiveKomodoState(
        exists=True,
        stack_id="stack-chat-gen-1-slot-a",
        workload_id=req.workload_id,
        operation_id=req.operation_id,
        deployment_digest=req.deployment_digest,
        running_image=req.image,
        running_image_digest=req.image_digest,
        generation=1,
        auto_update_enabled=False,
        healthy=False,
        readback_authoritative=True,
    )
    events.clear()
    rep_unhealthy = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_unhealthy.outcomes[0].status == "rolled_back_candidate"
    assert rep_unhealthy.outcomes[0].recovered_from_unknown is True
    assert ("chat", "cde-1", req.workload_id, True) in komodo.stopped_services
    assert len(gw.removed_candidates) == 1
    assert "chat" not in engine.state.active_cutovers

    # Deletion after an unhealthy timed-out candidate ALSO settles recovery and cleans up cleanly!
    komodo.timeout_services.add("chat")
    rep_timeout_2 = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_timeout_2.outcomes[0].status == "komodo_timeout"
    req_2 = komodo.converge_requests[-1]
    komodo.live_state[req_2.workload_id] = LiveKomodoState(
        exists=True,
        stack_id=f"stack-{req_2.workload_id}",
        workload_id=req_2.workload_id,
        operation_id=req_2.operation_id,
        deployment_digest=req_2.deployment_digest,
        running_image=req_2.image,
        running_image_digest=req_2.image_digest,
        generation=req_2.generation,
        auto_update_enabled=False,
        healthy=False,
        readback_authoritative=True,
    )
    delete_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v2["suite_release_sha256"], services=[])
    )
    rep_del = engine.reconcile(
        previous_manifest=cand_manifest,
        candidate_manifest=delete_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_del.status == "converged"
    assert rep_del.outcomes[0].status == "stopped_and_unrouted"
    assert ("chat", "cde-1", req_2.workload_id, True) in komodo.stopped_services
    assert "chat" not in engine.state.active_cutovers
    assert rel_v1["release_id"] == "v2026.12.1"


def test_atomic_release_floor_persisted_on_first_service_activation_before_later_crash(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("dispatch", service_ref="services/dispatch", machine="cde-1"),
            ],
        )
    )
    m_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("dispatch", service_ref="services/dispatch", machine="cde-1"),
            ],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)

    class CrashOnSecondServiceKomodo(FakeKomodoAdapter):
        def converge_stack(self, request: Any) -> Any:
            if request.service_name == "dispatch":
                raise RuntimeError("simulated controller crash on service #2")
            return super().converge_stack(request)

    komodo = CrashOnSecondServiceKomodo(events, journal_dir=tmp_path)
    _seed_admitted_state(state_path, m_v1)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    with pytest.raises(RuntimeError, match="simulated controller crash"):
        engine.reconcile(
            previous_manifest=m_v1,
            candidate_manifest=m_v2,
            suite_release=rel_v2,
            suite_release_lock=lock_v2,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )

    # Even though pass aborted on service #2, service #1 activated and persisted release_floor!
    reloaded = ReconcileState.load(state_path)
    assert reloaded.release_floor is not None
    assert reloaded.release_floor.suite_release_sha256 == lock_v2["suite_release_sha256"]

    # Restarting controller MUST reject unapproved downgrade to v1!
    fresh_engine = ReconcileEngine(
        gateway=gw,
        komodo=FakeKomodoAdapter([], journal_dir=tmp_path),
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    with pytest.raises(PlanError, match="release_floor"):
        fresh_engine.reconcile(
            previous_manifest=m_v2,
            candidate_manifest=m_v1,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )


def test_controller_lifecycle_lease_blocks_concurrent_engines(tmp_path: Path) -> None:
    import threading

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    entered = threading.Event()
    release_first = threading.Event()
    events: list[str] = []
    gw = FakeGatewayAdapter(events)

    class BlockingKomodo(FakeKomodoAdapter):
        def converge_stack(self, request: Any) -> Any:
            entered.set()
            assert release_first.wait(timeout=5.0)
            return super().converge_stack(request)

    komodo_1 = BlockingKomodo(events, journal_dir=tmp_path)
    _seed_admitted_state(state_path, prev_manifest)
    engine_1 = ReconcileEngine(
        gateway=gw,
        komodo=komodo_1,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    result_1: list[Any] = []

    def _run_first() -> None:
        result_1.append(
            engine_1.reconcile(
                previous_manifest=prev_manifest,
                candidate_manifest=cand_manifest,
                suite_release=rel_v2,
                suite_release_lock=lock_v2,
                trusted_public_keys=trusted,
                source_revision=REV_2,
            )
        )

    thread = threading.Thread(target=_run_first)
    thread.start()
    try:
        assert entered.wait(timeout=5.0)
        # Second concurrent engine targeting same state/journal fails closed on lifecycle lease!
        engine_2 = ReconcileEngine(
            gateway=FakeGatewayAdapter([]),
            komodo=FakeKomodoAdapter([], journal_dir=tmp_path),
            journal_factory=_journal_factory(tmp_path),
            state_path=state_path,
        )
        with pytest.raises(PlanError, match="controller lifecycle lease"):
            engine_2.reconcile(
                previous_manifest=prev_manifest,
                candidate_manifest=cand_manifest,
                suite_release=rel_v2,
                suite_release_lock=lock_v2,
                trusted_public_keys=trusted,
                source_revision=REV_2,
            )
    finally:
        release_first.set()
        thread.join(timeout=5.0)

    assert len(result_1) == 1
    assert result_1[0].status == "converged"
    assert rel_v1["release_id"] == "v2026.12.1"


def test_pending_predecessor_retirement_persists_across_unreachable_host_and_completes_on_return(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_on_1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_on_2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-2")],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    probe = FakeHostProbe()

    # Pass 1: Deploy chat on cde-1
    m_empty_1 = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    _seed_admitted_state(state_path, m_empty_1)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        host_probe=probe,
        state_path=state_path,
    )
    rep_1 = engine.reconcile(
        previous_manifest=m_empty_1,
        candidate_manifest=m_on_1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_1.status == "converged"
    pred_workload = engine.state.last_known_good["chat"].workload_id

    # Pass 2: Move chat from cde-1 -> cde-2 while cde-1 is UNREACHABLE!
    probe.unreachable.add("cde-1")
    move_approval = sign_explicit_approval(
        previous_digest=str(m_on_1["canonical_digest"]),
        candidate_digest=str(m_on_2["canonical_digest"]),
        source_revision=REV_2,
        approved_items=[
            {
                "kind": "ServiceDeployment",
                "name": "chat",
                "action": "changed",
                "reasons": ["machine_move"],
            }
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    rep_move = engine.reconcile(
        previous_manifest=m_on_1,
        candidate_manifest=m_on_2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        explicit_approvals=move_approval,
    )
    # Successor on cde-2 serves normally while predecessor identity is durably preserved!
    assert rep_move.status == "converged"
    assert engine.state.last_known_good["chat"].machine == "cde-2"
    assert len(engine.state.pending_retirements) == 1
    assert engine.state.pending_retirements[0].machine == "cde-1"
    assert engine.state.pending_retirements[0].workload_id == pred_workload
    assert all(m != "cde-1" for _, m, _, _ in komodo.stopped_services)

    # Pass 3: Host cde-1 returns -> reloaded engine retires that exact predecessor and clears record!
    probe.unreachable.discard("cde-1")
    reloaded_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        host_probe=probe,
        state_path=state_path,
    )
    rep_return = reloaded_engine.reconcile(
        previous_manifest=m_on_2,
        candidate_manifest=m_on_2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_return.status == "converged"
    assert ("chat", "cde-1", pred_workload, True) in komodo.stopped_services
    assert reloaded_engine.state.pending_retirements == []
    assert ReconcileState.load(state_path).pending_retirements == []


def test_timeout_on_machine_a_then_move_to_machine_b_recovers_original_before_cleanup(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    m_on_1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_on_2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-2")],
        )
    )
    move_approval = sign_explicit_approval(
        previous_digest=str(m_on_1["canonical_digest"]),
        candidate_digest=str(m_on_2["canonical_digest"]),
        source_revision=REV_2,
        approved_items=[
            {
                "kind": "ServiceDeployment",
                "name": "chat",
                "action": "changed",
                "reasons": ["machine_move"],
            }
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    komodo.timeout_services.add("chat")
    _seed_admitted_state(state_path, m_empty)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )

    # Pass 1: Timeout on cde-1 leaves staged_candidate checkpoint + UNKNOWN journal on cde-1.
    rep_timeout = engine.reconcile(
        previous_manifest=m_empty,
        candidate_manifest=m_on_1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_timeout.outcomes[0].status == "komodo_timeout"
    req_a = komodo.converge_requests[0]
    assert req_a.machine == "cde-1"
    assert "chat" in engine.state.active_cutovers

    # Pass 2: Manifest moves chat -> cde-2 while cde-1 create is STILL unresolved (in_progress).
    komodo.live_state[req_a.workload_id] = LiveKomodoState(
        exists=True,
        workload_id=req_a.workload_id,
        generation=req_a.generation,
        in_progress=True,
    )
    events.clear()
    rep_blocked = engine.reconcile(
        previous_manifest=m_on_1,
        candidate_manifest=m_on_2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        explicit_approvals=move_approval,
    )
    assert rep_blocked.status == "partial_failure"
    assert rep_blocked.outcomes[0].status == "recovery_pending"
    assert rep_blocked.outcomes[0].machine == "cde-1"
    # Original checkpoint MUST be retained and NO workload allocated on cde-2!
    assert engine.state.active_cutovers["chat"].machine == "cde-1"
    assert engine.state.active_cutovers["chat"].candidate_workload_id == req_a.workload_id
    assert len(komodo.converge_requests) == 1
    assert komodo.stopped_services == []

    # Pass 3: cde-1 readback proves original create completed -> settles cde-1, cleans up cde-1
    # candidate, recovers cde-2 journal separately, and converges chat cleanly on cde-2!
    komodo.live_state[req_a.workload_id] = LiveKomodoState(
        exists=True,
        stack_id=f"stack-{req_a.workload_id}",
        workload_id=req_a.workload_id,
        operation_id=req_a.operation_id,
        deployment_digest=req_a.deployment_digest,
        running_image=req_a.image,
        running_image_digest=req_a.image_digest,
        generation=req_a.generation,
        auto_update_enabled=False,
        healthy=True,
        readback_authoritative=True,
    )
    events.clear()
    rep_moved = engine.reconcile(
        candidate_manifest=m_on_2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_moved.status == "converged"
    assert rep_moved.outcomes[0].machine == "cde-2"
    assert rep_moved.outcomes[0].recovered_from_unknown is True
    assert ("chat", "cde-1", req_a.workload_id, True) in komodo.stopped_services
    assert engine.state.last_known_good["chat"].machine == "cde-2"
    assert "chat" not in engine.state.active_cutovers


def test_crash_between_journal_acceptance_and_evidence_persistence_during_update_recovers(
    tmp_path: Path,
) -> None:
    from fleet_manager.reconciler_journal import (
        intent_from_dict,
        journal_accept_named_external,
        journal_begin_external,
        journal_retain_evidence,
        physical_resource_id,
    )

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    jf = _journal_factory(tmp_path)
    m_empty_crash = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    _seed_admitted_state(state_path, m_empty_crash)
    engine = ReconcileEngine(gateway=gw, komodo=komodo, journal_factory=jf, state_path=state_path)

    # Converge gen 1 so an existing serving Stack exists on cde-1!
    rep_v1 = engine.reconcile(
        previous_manifest=m_empty_crash,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_v1.status == "converged"
    serving_g1 = engine.state.last_known_good["chat"]

    # Simulate crash AFTER journal_accept_named_external (status='accepted', gen 2) and BEFORE
    # journal_retain_evidence('intended-effect') and journal_begin_external!
    resource = physical_resource_id("cde-1", "chat")
    journal = jf("cde-1")
    unsent_intent = intent_from_dict(
        {
            "schema": "fleet-manager.operation-intent",
            "version": 1,
            "operation": "reconcile-chat-g2-crashedbeforeevidence",
            "authority": "fleet-controller",
            "principal": "reconciler",
            "account": "controller",
            "target": "cde-1",
            "generation": 2,
            "command": "manager.converge",
            "parameters": {"deployment": "a" * 64},
        }
    )
    journal_accept_named_external(journal, unsent_intent, resource=resource)
    engine.state.active_cutovers["chat"] = CutoverCheckpoint(
        service_name="chat",
        phase="staged_candidate",
        machine="cde-1",
        generation=2,
        candidate_workload_id="chat-gen-2-slot-b",
        candidate_route_id="cand-chat-unsent",
        image=rel_v2["services"]["services/chat"]["image"],
        slot="chat-slot",
        path_prefix="/chat",
        state_schema_version=1,
        compatible_from=1,
        desired_digest="b" * 64,
        suite_release_sha256=str(lock_v2["suite_release_sha256"]),
        predecessor_generation=1,
        predecessor_machine="cde-1",
        predecessor_workload_id=serving_g1.workload_id,
        predecessor_stack_id=serving_g1.stack_id,
    )
    engine.state.save(state_path)

    # Next reconcile MUST cancel known-unsent accepted gen 2 cleanly (never deadlock on gen 1 Stack!)
    # and converge v2 as gen 3 without ever stopping the unsent gen 2 workload!
    events.clear()
    reloaded = ReconcileEngine(gateway=gw, komodo=komodo, journal_factory=jf, state_path=state_path)
    rep_v2 = reloaded.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_v2.status == "converged"
    assert rep_v2.outcomes[0].generation == 3
    assert ("chat", "cand-chat-unsent") in gw.removed_candidates
    assert ("chat", "cde-1", "chat-gen-2-slot-b", True) not in komodo.stopped_services
    assert ("chat", "cde-1", serving_g1.workload_id, True) in komodo.stopped_services

    # Also verify crash AFTER unsent-cancellation + begin_external (status='unknown') before reconcile!
    unsent_intent_2 = intent_from_dict(
        {
            "schema": "fleet-manager.operation-intent",
            "version": 1,
            "operation": "reconcile-chat-g4-crashedmidcancel",
            "authority": "fleet-controller",
            "principal": "reconciler",
            "account": "controller",
            "target": "cde-1",
            "generation": 4,
            "command": "manager.converge",
            "parameters": {"deployment": "c" * 64},
        }
    )
    journal_accept_named_external(journal, unsent_intent_2, resource=resource)
    journal_retain_evidence(
        journal,
        unsent_intent_2,
        name="unsent-cancellation",
        evidence={"canceled_before_send": True, "generation": 4},
    )
    assert journal_begin_external(journal, unsent_intent_2) is True
    m_v2_cfg = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1", config={"k": "v"})
            ],
        )
    )
    rep_after_mid_cancel = reloaded.reconcile(
        previous_manifest=m_v2,
        candidate_manifest=m_v2_cfg,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_after_mid_cancel.status == "converged"
    assert rep_after_mid_cancel.outcomes[0].generation == 5


def test_controller_installation_profile_declares_single_instance_lease(tmp_path: Path) -> None:
    import sys

    if sys.version_info >= (3, 11):
        import tomllib
    else:
        import tomli as tomllib

    from fleet_manager.reconciler_journal import controller_lifecycle_lease

    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    extras = data["project"]["optional-dependencies"]
    komodo_host = extras["komodo-host"]
    assert any(req.startswith("agent-single-instance-lease") for req in komodo_host)
    assert any(req.startswith("cryptography") for req in komodo_host)
    assert any(req.startswith("aiohttp") for req in komodo_host)
    assert any(req.startswith("agent-procutil") for req in komodo_host)

    lock_file = tmp_path / ".controller.reconcile.lock"
    with controller_lifecycle_lease(lock_file):
        with pytest.raises(PlanError, match="controller lifecycle lease"):
            with controller_lifecycle_lease(lock_file):
                pass


def test_uncertain_promotion_flip_with_lost_response_preserved_across_manifest_change(
    tmp_path: Path,
) -> None:
    from fleet_manager.reconciler import ReadinessCheckResult

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    rel_v3, lock_v3, _, _, _ = _make_release("v2026.12.3", seed=3, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_v3 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v3["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )

    events: list[str] = []

    class LostResponseAfterFlipGateway(FakeGatewayAdapter):
        def __init__(self, log: list[str]) -> None:
            super().__init__(log)
            self.lose_next_flip_response = False

        def flip_serving_route(
            self,
            service_name: str,
            *,
            candidate_route_id: str,
            generation: int,
            slot: str,
            path_prefix: str,
        ) -> str:
            result = super().flip_serving_route(
                service_name,
                candidate_route_id=candidate_route_id,
                generation=generation,
                slot=slot,
                path_prefix=path_prefix,
            )
            if self.lose_next_flip_response:
                self.lose_next_flip_response = False
                raise TimeoutError("simulated gateway HTTP response timeout after flip applied")
            return result

    gw = LostResponseAfterFlipGateway(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    m_empty_unc = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    _seed_admitted_state(state_path, m_empty_unc)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )

    # Converge gen 1.
    rep_1 = engine.reconcile(
        previous_manifest=m_empty_unc,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_1.status == "converged"
    g1_workload = engine.state.last_known_good["chat"].workload_id

    # Roll out v2 (gen 2): Gateway APPLIES the flip, then response times out!
    gw.lose_next_flip_response = True
    rep_2 = engine.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_2.status == "partial_failure"
    assert rep_2.outcomes[0].status == "gateway_timeout"
    assert engine.state.active_cutovers["chat"].phase == "verified_candidate"
    g2_workload = engine.state.active_cutovers["chat"].candidate_workload_id
    assert gw.serving_routes["chat"] == ("serving-chat-g2", 2)

    # Subcase A: If Gateway readback is non-authoritative on manifest change -> MUST NOT tear down gen 2!
    gw.serving_route_overrides["chat"] = LiveGatewayRouteState(
        exists=True, readback_authoritative=False
    )
    rep_unauth = engine.reconcile(
        previous_manifest=m_v2,
        candidate_manifest=m_v3,
        suite_release=rel_v3,
        suite_release_lock=lock_v3,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_unauth.outcomes[0].status == "recovery_pending"
    assert engine.state.active_cutovers["chat"].candidate_workload_id == g2_workload
    assert all(wid != g2_workload for _, _, wid, _ in komodo.stopped_services)

    # Subcase B: Authoritative Gateway readback matches gen 2; manifest changed to v3 whose
    # readiness FAILS -> gen 2 MUST be promoted & preserved (NEVER stopped as stale candidate!),
    # gen 1 retired, and failing v3 rolled back leaving gen 2 serving in last_known_good!
    gw.serving_route_overrides.pop("chat", None)
    komodo.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False, state_compatible=True, reason="v3-unhealthy"
    )
    rep_3 = engine.reconcile(
        candidate_manifest=m_v3,
        suite_release=rel_v3,
        suite_release_lock=lock_v3,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_3.outcomes[0].status == "rolled_back_candidate"
    assert engine.state.last_known_good["chat"].generation == 2
    assert engine.state.last_known_good["chat"].workload_id == g2_workload
    assert ("chat", "cde-1", g1_workload, True) in komodo.stopped_services
    assert all(wid != g2_workload for _, _, wid, _ in komodo.stopped_services)


def test_readiness_timeout_isolated_per_service_so_siblings_converge(tmp_path: Path) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    m_two = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("dispatch", service_ref="services/dispatch", machine="cde-1"),
            ],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)

    class ReadinessTimeoutKomodo(FakeKomodoAdapter):
        def __init__(self, log: list[str], *, journal_dir: Path) -> None:
            super().__init__(log, journal_dir=journal_dir)
            self.readiness_timeout_services: set[str] = set()

        def verify_candidate_readiness(self, service_name: str, **kwargs: Any) -> Any:
            if service_name in self.readiness_timeout_services:
                self.readiness_timeout_services.remove(service_name)
                raise TimeoutError(f"readiness timed out for {service_name}")
            return super().verify_candidate_readiness(service_name, **kwargs)

    komodo = ReadinessTimeoutKomodo(events, journal_dir=tmp_path)
    komodo.readiness_timeout_services.add("chat")
    _seed_admitted_state(state_path, m_empty)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )

    # Pass 1: chat readiness raises TimeoutError -> isolated per service, checkpoint retained,
    # and independent sibling dispatch STILL converges cleanly!
    rep_1 = engine.reconcile(
        previous_manifest=m_empty,
        candidate_manifest=m_two,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_1.status == "partial_failure"
    by_svc = {o.service_name: o for o in rep_1.outcomes}
    assert by_svc["chat"].status == "readiness_timeout"
    assert by_svc["dispatch"].status == "converged"
    assert engine.state.active_cutovers["chat"].phase == "converged_candidate"
    assert "dispatch" in engine.state.last_known_good
    assert "chat" not in engine.state.last_known_good

    # Pass 2: chat readiness now succeeds -> resumes directly from converged_candidate (NO second
    # converge_stack!) while dispatch remains up_to_date!
    converge_count_before = sum(1 for r in komodo.converge_requests if r.service_name == "chat")
    rep_2 = engine.reconcile(
        previous_manifest=m_two,
        candidate_manifest=m_two,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_2.status == "converged"
    by_svc_2 = {o.service_name: o for o in rep_2.outcomes}
    assert by_svc_2["chat"].status == "converged"
    assert by_svc_2["chat"].resumed_from_phase == "converged_candidate"
    assert by_svc_2["dispatch"].status == "up_to_date"
    assert sum(1 for r in komodo.converge_requests if r.service_name == "chat") == converge_count_before
    assert rel_v1["release_id"] == "v2026.12.1"


def test_delete_timeout_recovers_all_recorded_workloads_and_resumes_incomplete_stops(
    tmp_path: Path,
) -> None:
    from fleet_manager.reconciler import KomodoTimeoutError

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    prev_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    delete_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v2["suite_release_sha256"], services=[])
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)

    class PartialStopTimeoutKomodo(FakeKomodoAdapter):
        def __init__(self, log: list[str], *, journal_dir: Path) -> None:
            super().__init__(log, journal_dir=journal_dir)
            self.timeout_stop_workloads: set[str] = set()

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
            if workload_id in self.timeout_stop_workloads:
                self.timeout_stop_workloads.remove(workload_id)
                raise KomodoTimeoutError(f"simulated stop timeout on {workload_id}")
            super().stop_service(
                service_name,
                machine=machine,
                resource=resource,
                preserve_volumes=preserve_volumes,
                workload_id=workload_id,
                stack_id=stack_id,
            )
            if workload_id:
                self.live_state[workload_id] = LiveKomodoState(
                    exists=False, workload_id=workload_id, readback_authoritative=True
                )

    komodo = PartialStopTimeoutKomodo(events, journal_dir=tmp_path)
    w1 = "chat-gen-1-slot-a"
    w2 = "chat-gen-2-slot-b"
    komodo.live_state[w1] = LiveKomodoState(
        exists=True,
        stack_id=f"stack-{w1}",
        workload_id=w1,
        generation=1,
        readback_authoritative=True,
    )
    komodo.live_state[w2] = LiveKomodoState(
        exists=True,
        stack_id=f"stack-{w2}",
        workload_id=w2,
        generation=2,
        readback_authoritative=True,
    )
    komodo.timeout_stop_workloads.add(w2)

    state = _admitted_state(
        prev_manifest,
        last_known_good={
            "chat": LastKnownGood(
                service_name="chat",
                machine="cde-1",
                generation=1,
                image=rel_v1["services"]["services/chat"]["image"],
                stack_id=f"stack-{w1}",
                workload_id=w1,
                serving_route_id="serving-chat-g1",
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
            )
        },
        active_cutovers={
            "chat": CutoverCheckpoint(
                service_name="chat",
                phase="converged_candidate",
                machine="cde-1",
                generation=2,
                candidate_workload_id=w2,
                candidate_route_id="cand-chat-2",
                candidate_stack_id=f"stack-{w2}",
                image=rel_v2["services"]["services/chat"]["image"],
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
                compatible_from=1,
                desired_digest="d" * 64,
                suite_release_sha256=str(lock_v2["suite_release_sha256"]),
            )
        },
    )
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=state,
        state_path=state_path,
    )

    # Pass 1: w1 stops cleanly (now absent), w2 times out (still running) -> UNKNOWN in journal!
    rep_1 = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=delete_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_1.outcomes[0].action == "delete"
    assert rep_1.outcomes[0].status == "komodo_timeout"
    assert ("chat", "cde-1", w1, True) in komodo.stopped_services
    assert all(wid != w2 for _, _, wid, _ in komodo.stopped_services)

    # Subcase A: While w2 has non-authoritative readback -> MUST keep UNKNOWN!
    komodo.live_state[w2] = LiveKomodoState(
        exists=True,
        stack_id=f"stack-{w2}",
        workload_id=w2,
        generation=2,
        readback_authoritative=False,
    )
    rep_unauth = engine.reconcile(
        candidate_manifest=delete_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_unauth.outcomes[0].status == "unknown"
    assert "inconclusive-delete-readback" in (rep_unauth.outcomes[0].reason or "")

    # Subcase B: Authoritative readback confirms w1 absent and w2 still running (not in_progress) ->
    # resumes idempotent stop ONLY on w2, settles journal, and completes deletion cleanly!
    komodo.live_state[w2] = LiveKomodoState(
        exists=True,
        stack_id=f"stack-{w2}",
        workload_id=w2,
        generation=2,
        in_progress=False,
        readback_authoritative=True,
    )
    komodo.stopped_services.clear()
    rep_2 = engine.reconcile(
        candidate_manifest=delete_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_2.status == "converged"
    assert rep_2.outcomes[0].action == "delete"
    assert rep_2.outcomes[0].status == "stopped_and_unrouted"
    assert rep_2.outcomes[0].recovered_from_unknown is True
    # Only remaining running target w2 was resumed; already-absent w1 was NOT redundantly stopped!
    assert komodo.stopped_services == [("chat", "cde-1", w2, True)]
    assert "chat" not in engine.state.last_known_good
    assert "chat" not in engine.state.active_cutovers
    j1 = NodeJournal(
        tmp_path / "cde-1.sqlite3",
        authority="fleet-controller",
        installation="controller",
        target="cde-1",
        existing_only=True,
    )
    rec = cast(Any, j1).inspect_named_external(resource="cde-1.chat-stack")
    assert rec is not None and rec.to_dict()["status"] == "succeeded"


def test_converged_checkpoint_persisted_before_terminal_receipt_and_resumes_readiness(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )

    # Case A: Crash AFTER persisting converged_candidate checkpoint, BEFORE terminal succeeded receipt.
    state_a = tmp_path / "case-a-state.json"
    jdir_a = tmp_path / "case-a-journals"
    jdir_a.mkdir()
    events_a: list[str] = []
    gw_a = FakeGatewayAdapter(events_a)
    komodo_a = FakeKomodoAdapter(events_a, journal_dir=jdir_a)

    class _CrashOnSucceededReceipt:
        def __init__(self, inner: NodeJournal) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def reconcile(self, intent: Any, receipt: Any) -> Any:
            if receipt.to_dict().get("status") == "succeeded":
                raise RuntimeError("simulated crash between checkpoint persist and journal settle")
            return self._inner.reconcile(intent, receipt)

    base_factory_a = _journal_factory(jdir_a)
    _seed_admitted_state(state_a, manifest)
    crash_engine = ReconcileEngine(
        gateway=gw_a,
        komodo=komodo_a,
        journal_factory=lambda m: cast(NodeJournal, _CrashOnSucceededReceipt(base_factory_a(m))),
        state_path=state_a,
        lock_path=jdir_a / ".reconcile.lock",
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        crash_engine.reconcile(
            previous_manifest=manifest,
            candidate_manifest=manifest,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_1,
        )
    # Checkpoint was ALREADY durably persisted at converged_candidate before the journal write!
    persisted_a = ReconcileState.load(state_a)
    assert persisted_a.active_cutovers["chat"].phase == "converged_candidate"
    assert persisted_a.active_cutovers["chat"].candidate_stack_id is not None
    assert len(komodo_a.converge_requests) == 1
    assert komodo_a.stopped_services == []

    # Next pass settles the in-flight journal via live readback and resumes readiness WITHOUT
    # stopping the completed candidate or deploying another generation!
    resumed_engine_a = ReconcileEngine(
        gateway=gw_a,
        komodo=komodo_a,
        journal_factory=base_factory_a,
        state_path=state_a,
    )
    rep_a = resumed_engine_a.reconcile(
        previous_manifest=manifest,
        candidate_manifest=manifest,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_a.status == "converged"
    assert rep_a.outcomes[0].generation == 1
    assert rep_a.outcomes[0].resumed_from_phase == "converged_candidate"
    assert rep_a.outcomes[0].recovered_from_unknown is True
    assert len(komodo_a.converge_requests) == 1
    assert komodo_a.stopped_services == []

    # Case B: Legacy/pre-existing staged_candidate checkpoint with an already-succeeded journal
    # receipt also resumes readiness via live readback instead of stopping & redeploying.
    state_b = tmp_path / "case-b-state.json"
    jdir_b = tmp_path / "case-b-journals"
    jdir_b.mkdir()
    events_b: list[str] = []
    gw_b = FakeGatewayAdapter(events_b)

    class _ReadinessTimeoutOnceKomodo(FakeKomodoAdapter):
        def __init__(self, ev: list[str], jdir: Path) -> None:
            super().__init__(ev, journal_dir=jdir)
            self.timeout_once = True

        def verify_candidate_readiness(self, service_name: str, **kwargs: Any) -> ReadinessCheckResult:
            if self.timeout_once:
                self.timeout_once = False
                raise TimeoutError("simulated readiness timeout")
            return super().verify_candidate_readiness(service_name, **kwargs)

    komodo_b = _ReadinessTimeoutOnceKomodo(events_b, jdir_b)
    base_factory_b = _journal_factory(jdir_b)

    # First run with readiness_timeout so journal is already settled "succeeded" and candidate runs.
    _seed_admitted_state(state_b, manifest)
    engine_b1 = ReconcileEngine(
        gateway=gw_b,
        komodo=komodo_b,
        journal_factory=base_factory_b,
        state_path=state_b,
    )
    rep_b1 = engine_b1.reconcile(
        previous_manifest=manifest,
        candidate_manifest=manifest,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_b1.outcomes[0].status == "readiness_timeout"
    assert len(komodo_b.converge_requests) == 1
    # Simulate a pre-fix crash where checkpoint remained staged_candidate despite terminal receipt.
    loaded_b = ReconcileState.load(state_b)
    cp_b = loaded_b.active_cutovers["chat"]
    loaded_b.active_cutovers["chat"] = CutoverCheckpoint(
        **{**cp_b.as_dict(), "phase": "staged_candidate", "candidate_stack_id": None}
    )
    loaded_b.save(state_b)

    engine_b2 = ReconcileEngine(
        gateway=gw_b,
        komodo=komodo_b,
        journal_factory=base_factory_b,
        state_path=state_b,
    )
    rep_b2 = engine_b2.reconcile(
        previous_manifest=manifest,
        candidate_manifest=manifest,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_b2.status == "converged"
    assert rep_b2.outcomes[0].generation == 1
    assert rep_b2.outcomes[0].resumed_from_phase == "staged_candidate"
    assert len(komodo_b.converge_requests) == 1
    assert komodo_b.stopped_services == []


def test_lost_response_flip_recovery_advances_release_floor_and_blocks_unapproved_r1(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )

    events: list[str] = []

    class _LostResponseFlipGateway(FakeGatewayAdapter):
        def __init__(self, ev: list[str]) -> None:
            super().__init__(ev)
            self.lose_flip_response_once = False

        def flip_serving_route(
            self,
            service_name: str,
            *,
            candidate_route_id: str,
            generation: int,
            slot: str,
            path_prefix: str,
        ) -> str:
            serving_id = super().flip_serving_route(
                service_name,
                candidate_route_id=candidate_route_id,
                generation=generation,
                slot=slot,
                path_prefix=path_prefix,
            )
            if self.lose_flip_response_once:
                self.lose_flip_response_once = False
                raise TimeoutError("gateway response lost after applying flip")
            return serving_id

    gw = _LostResponseFlipGateway(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    jfactory = _journal_factory(tmp_path)

    # 1. Converge R1 cleanly -> release_floor is R1.
    _seed_admitted_state(state_path, m_v1)
    engine = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jfactory, state_path=state_path
    )
    rep1 = engine.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep1.status == "converged"
    assert rep1.release_floor_sha256 == lock_v1["suite_release_sha256"]

    # 2. Deploy R2; Gateway applies R2 flip at gen 2, then response is lost (TimeoutError).
    # Checkpoint stays at verified_candidate carrying R2's release metadata; floor is still R1.
    gw.lose_flip_response_once = True
    rep2 = engine.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep2.outcomes[0].status == "gateway_timeout"
    saved_after_timeout = ReconcileState.load(state_path)
    assert saved_after_timeout.release_floor is not None
    assert saved_after_timeout.release_floor.suite_release_sha256 == lock_v1["suite_release_sha256"]
    assert saved_after_timeout.active_cutovers["chat"].phase == "verified_candidate"
    assert saved_after_timeout.active_cutovers["chat"].suite_release_id == "v2026.12.2"
    converges_before = len(komodo.converge_requests)

    # 3. Later pass requests R1 WITHOUT rollback approval: recovers R2 as serving, advances and
    # persists release_floor to R2, and REJECTS deploying R1 in the same pass!
    engine_r1 = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jfactory, state_path=state_path
    )
    with pytest.raises(PlanError, match="release_floor"):
        engine_r1.reconcile(
            previous_manifest=m_v2,
            candidate_manifest=m_v1,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert len(komodo.converge_requests) == converges_before
    persisted_after_recovery = ReconcileState.load(state_path)
    assert persisted_after_recovery.release_floor is not None
    assert (
        persisted_after_recovery.release_floor.suite_release_sha256
        == lock_v2["suite_release_sha256"]
    )
    assert persisted_after_recovery.last_known_good["chat"].generation == 2
    assert "chat" not in persisted_after_recovery.active_cutovers

    # 4. Signed rollback approval bound to (R2 -> R1) succeeds cleanly.
    rollback_approval = sign_rollback_approval(
        from_release_sha256=str(lock_v2["suite_release_sha256"]),
        to_release_sha256=str(lock_v1["suite_release_sha256"]),
        source_revision=REV_2,
        reason="approved rollback after recovering R2 flip",
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    rep_rb = engine_r1.reconcile(
        previous_manifest=m_v2,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        rollback_approval=rollback_approval,
    )
    assert rep_rb.status == "converged"
    assert rep_rb.release_floor_sha256 == lock_v1["suite_release_sha256"]


def test_failed_candidate_teardown_timeout_retains_checkpoint_and_continues_siblings(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    state_path = tmp_path / "controller-state.json"
    m1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    m2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    config={"logLevel": "debug"},
                ),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )

    events: list[str] = []
    gw = FakeGatewayAdapter(events)

    class _StopTimeoutKomodo(FakeKomodoAdapter):
        def __init__(self, ev: list[str], jdir: Path) -> None:
            super().__init__(ev, journal_dir=jdir)
            self.fail_stop_for: set[str] = set()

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
            if service_name in self.fail_stop_for:
                raise KomodoTimeoutError("stop timed out during candidate teardown")
            super().stop_service(
                service_name,
                machine=machine,
                resource=resource,
                preserve_volumes=preserve_volumes,
                workload_id=workload_id,
                stack_id=stack_id,
            )

    komodo = _StopTimeoutKomodo(events, tmp_path)
    komodo.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False, state_compatible=True, reason="candidate-not-ready"
    )
    komodo.fail_stop_for.add("chat")
    _seed_admitted_state(state_path, m1)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )

    # Pass 1: chat fails readiness and stop_service times out -> per-service recovery_pending,
    # checkpoint retained with teardown_pending=True, AND independent sibling index still converges!
    rep1 = engine.reconcile(
        previous_manifest=m1,
        candidate_manifest=m1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep1.status == "partial_failure"
    by_svc_1 = {item.service_name: item for item in rep1.outcomes}
    assert by_svc_1["chat"].status == "recovery_pending"
    assert by_svc_1["chat"].reason == "candidate-teardown-stop-timeout-checkpoint-retained"
    assert by_svc_1["index"].status == "converged"
    saved1 = ReconcileState.load(state_path)
    assert "chat" in saved1.active_cutovers
    assert saved1.active_cutovers["chat"].teardown_pending is True
    chat_converges_after_p1 = sum(1 for r in komodo.converge_requests if r.service_name == "chat")
    assert chat_converges_after_p1 == 1

    # Pass 2: Manifest changes for chat, stop_service still times out -> honors pending teardown
    # (does NOT deploy another candidate on top of the unstopped failed one), sibling stays healthy!
    komodo.readiness_overrides.pop("chat", None)
    rep2 = engine.reconcile(
        previous_manifest=m1,
        candidate_manifest=m2,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep2.status == "partial_failure"
    by_svc_2 = {item.service_name: item for item in rep2.outcomes}
    assert by_svc_2["chat"].status == "recovery_pending"
    assert by_svc_2["index"].status == "up_to_date"
    assert sum(1 for r in komodo.converge_requests if r.service_name == "chat") == 1

    # Pass 3: stop_service succeeds -> finishes tearing down failed gen 1 and converges m2 at gen 2!
    komodo.fail_stop_for.discard("chat")
    rep3 = engine.reconcile(
        candidate_manifest=m2,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep3.status == "converged"
    by_svc_3 = {item.service_name: item for item in rep3.outcomes}
    assert by_svc_3["chat"].status == "converged"
    assert by_svc_3["chat"].generation == 2
    assert any(svc == "chat" and wid == "chat-gen-1-slot-a" for svc, _, wid, _ in komodo.stopped_services)
    assert "chat" not in engine.state.active_cutovers


def test_predecessor_drain_timeout_retains_checkpoint_and_continues_siblings(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    m_v2_cfg = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    config={"logLevel": "debug"},
                ),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )

    events: list[str] = []

    class _DrainTimeoutGateway(FakeGatewayAdapter):
        def __init__(self, ev: list[str]) -> None:
            super().__init__(ev)
            self.fail_drain_for: set[str] = set()

        def drain_and_fence_predecessor(
            self,
            service_name: str,
            *,
            predecessor_generation: int | None,
            active_generation: int,
        ) -> None:
            if service_name in self.fail_drain_for:
                raise TimeoutError("gateway predecessor drain timed out")
            super().drain_and_fence_predecessor(
                service_name,
                predecessor_generation=predecessor_generation,
                active_generation=active_generation,
            )

    gw = _DrainTimeoutGateway(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    _seed_admitted_state(state_path, m_v1)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )

    # Seed chat at R1 gen 1 (both chat and index already present in manifest for standing admission).
    rep_seed = engine.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_seed.status == "converged"

    # Pass 1: Upgrade chat to R2 (and reconcile sibling index) with drain timeout on chat ->
    # chat returns recovery_pending with flipped_serving checkpoint retained, index converges!
    gw.fail_drain_for.add("chat")
    rep1 = engine.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep1.status == "partial_failure"
    by_svc_1 = {item.service_name: item for item in rep1.outcomes}
    assert by_svc_1["chat"].status == "recovery_pending"
    assert by_svc_1["chat"].reason == "predecessor-drain-timeout-checkpoint-retained"
    assert by_svc_1["index"].status == "converged"
    saved1 = ReconcileState.load(state_path)
    assert saved1.active_cutovers["chat"].phase == "flipped_serving"
    chat_converges_p1 = sum(1 for r in komodo.converge_requests if r.service_name == "chat")
    assert chat_converges_p1 == 2

    # Pass 2: Manifest for chat changes while drain STILL times out -> caller honors the pending
    # outcome (never tears down flipped gen 2 or deploys gen 3), sibling index stays up_to_date!
    rep2 = engine.reconcile(
        previous_manifest=m_v2,
        candidate_manifest=m_v2_cfg,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep2.status == "partial_failure"
    by_svc_2 = {item.service_name: item for item in rep2.outcomes}
    assert by_svc_2["chat"].status == "recovery_pending"
    assert by_svc_2["index"].status == "up_to_date"
    assert sum(1 for r in komodo.converge_requests if r.service_name == "chat") == 2
    assert all(wid != "chat-gen-2-slot-b" for _, _, wid, _ in komodo.stopped_services)

    # Pass 3: Drain succeeds -> completes gen 2 commit, stops gen 1, then converges m_v2_cfg at gen 3!
    gw.fail_drain_for.discard("chat")
    rep3 = engine.reconcile(
        candidate_manifest=m_v2_cfg,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep3.status == "converged"
    by_svc_3 = {item.service_name: item for item in rep3.outcomes}
    assert by_svc_3["chat"].status == "converged"
    assert by_svc_3["chat"].generation == 3
    assert "chat" not in engine.state.active_cutovers


def test_lost_response_flip_on_later_service_recovers_before_mutating_earlier_sibling(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_r1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    m_r2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    m_r1_mutating_chat = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    config={"logLevel": "debug"},
                ),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )

    events: list[str] = []

    class _LostFlipForIndexGateway(FakeGatewayAdapter):
        def __init__(self, ev: list[str]) -> None:
            super().__init__(ev)
            self.lose_flip_for: set[str] = set()

        def flip_serving_route(
            self,
            service_name: str,
            *,
            candidate_route_id: str,
            generation: int,
            slot: str,
            path_prefix: str,
        ) -> str:
            serving_id = super().flip_serving_route(
                service_name,
                candidate_route_id=candidate_route_id,
                generation=generation,
                slot=slot,
                path_prefix=path_prefix,
            )
            if service_name in self.lose_flip_for:
                self.lose_flip_for.discard(service_name)
                raise TimeoutError("gateway flip response lost after applying")
            return serving_id

    gw = _LostFlipForIndexGateway(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    jfactory = _journal_factory(tmp_path)
    _seed_admitted_state(state_path, m_r1)
    engine = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jfactory, state_path=state_path
    )

    # 1. Both chat and index converge at R1 -> release_floor is R1.
    rep1 = engine.reconcile(
        previous_manifest=m_r1,
        candidate_manifest=m_r1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep1.status == "converged"
    assert rep1.release_floor_sha256 == lock_v1["suite_release_sha256"]

    # 2. R2 pass: chat fails readiness (stays on R1), later service index flips on Gateway with
    # lost response -> release_floor stays R1 while index has verified_candidate checkpoint for R2.
    komodo.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False, state_compatible=True, reason="candidate-not-ready"
    )
    gw.lose_flip_for.add("index")
    rep2 = engine.reconcile(
        previous_manifest=m_r1,
        candidate_manifest=m_r2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep2.status == "partial_failure"
    saved_after_r2 = ReconcileState.load(state_path)
    assert saved_after_r2.release_floor is not None
    assert saved_after_r2.release_floor.suite_release_sha256 == lock_v1["suite_release_sha256"]
    assert saved_after_r2.active_cutovers["index"].phase == "verified_candidate"

    # 3. R1 pass modifying earlier sibling chat WITHOUT rollback approval MUST recover index's R2
    # activation, persist R2 as release_floor, and reject R1 BEFORE mutating chat!
    komodo.readiness_overrides.pop("chat", None)
    chat_converges_before = sum(1 for r in komodo.converge_requests if r.service_name == "chat")
    events.clear()
    engine_r1 = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jfactory, state_path=state_path
    )
    with pytest.raises(PlanError, match="release_floor"):
        engine_r1.reconcile(
            previous_manifest=m_r2,
            candidate_manifest=m_r1_mutating_chat,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert sum(1 for r in komodo.converge_requests if r.service_name == "chat") == chat_converges_before
    assert not any(ev.startswith(("gateway.stage_candidate:chat", "komodo.converge:chat")) for ev in events)
    persisted = ReconcileState.load(state_path)
    assert persisted.release_floor is not None
    assert persisted.release_floor.suite_release_sha256 == lock_v2["suite_release_sha256"]
    assert persisted.last_known_good["index"].generation == 2
    assert "index" not in persisted.active_cutovers


def test_deletion_after_lost_response_flip_recovers_activation_and_advances_floor(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)

    class _LostFlipGateway(FakeGatewayAdapter):
        def __init__(self, ev: list[str]) -> None:
            super().__init__(ev)
            self.lose_flip_for: set[str] = set()

        def flip_serving_route(
            self,
            service_name: str,
            *,
            candidate_route_id: str,
            generation: int,
            slot: str,
            path_prefix: str,
        ) -> str:
            serving_id = super().flip_serving_route(
                service_name,
                candidate_route_id=candidate_route_id,
                generation=generation,
                slot=slot,
                path_prefix=path_prefix,
            )
            if service_name in self.lose_flip_for:
                self.lose_flip_for.discard(service_name)
                raise TimeoutError("gateway flip response lost")
            return serving_id

    m_r1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    m_r2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    m_r1_delete_index = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_r2_delete_index = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )

    # Subcase A: Deleting index under an unapproved R1 manifest after lost-response R2 flip MUST
    # recover index's R2 activation, persist R2 floor, and reject R1 BEFORE deleting index!
    dir_a = tmp_path / "case_a"
    dir_a.mkdir()
    state_a = dir_a / "state.json"
    events_a: list[str] = []
    gw_a = _LostFlipGateway(events_a)
    komodo_a = FakeKomodoAdapter(events_a, journal_dir=dir_a)
    _seed_admitted_state(state_a, m_r1)
    eng_a = ReconcileEngine(
        gateway=gw_a, komodo=komodo_a, journal_factory=_journal_factory(dir_a), state_path=state_a
    )
    assert eng_a.reconcile(
        previous_manifest=m_r1,
        candidate_manifest=m_r1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    ).status == "converged"
    komodo_a.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False, state_compatible=True, reason="candidate-not-ready"
    )
    gw_a.lose_flip_for.add("index")
    eng_a.reconcile(
        previous_manifest=m_r1,
        candidate_manifest=m_r2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    komodo_a.readiness_overrides.pop("chat", None)
    with pytest.raises(PlanError, match="release_floor"):
        ReconcileEngine(
            gateway=gw_a, komodo=komodo_a, journal_factory=_journal_factory(dir_a), state_path=state_a
        ).reconcile(
            previous_manifest=m_r2,
            candidate_manifest=m_r1_delete_index,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert gw_a.unrouted == []
    saved_a = ReconcileState.load(state_a)
    assert saved_a.release_floor is not None
    assert saved_a.release_floor.suite_release_sha256 == lock_v2["suite_release_sha256"]
    assert "index" in saved_a.last_known_good

    # Subcase B: Deleting index under R2 after lost-response R2 flip still recovers index's R2
    # activation and persists R2 as release_floor even if chat stays un-upgraded/fails!
    dir_b = tmp_path / "case_b"
    dir_b.mkdir()
    state_b = dir_b / "state.json"
    events_b: list[str] = []
    gw_b = _LostFlipGateway(events_b)
    komodo_b = FakeKomodoAdapter(events_b, journal_dir=dir_b)
    _seed_admitted_state(state_b, m_r1)
    eng_b = ReconcileEngine(
        gateway=gw_b, komodo=komodo_b, journal_factory=_journal_factory(dir_b), state_path=state_b
    )
    assert eng_b.reconcile(
        previous_manifest=m_r1,
        candidate_manifest=m_r1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    ).status == "converged"
    komodo_b.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False, state_compatible=True, reason="candidate-not-ready"
    )
    gw_b.lose_flip_for.add("index")
    eng_b.reconcile(
        previous_manifest=m_r1,
        candidate_manifest=m_r2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    # Delete index under R2 while chat still fails readiness -> floor MUST still advance to R2!
    rep_del = ReconcileEngine(
        gateway=gw_b, komodo=komodo_b, journal_factory=_journal_factory(dir_b), state_path=state_b
    ).reconcile(
        previous_manifest=m_r2,
        candidate_manifest=m_r2_delete_index,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    by_svc_b = {item.service_name: item for item in rep_del.outcomes}
    assert by_svc_b["index"].action == "delete"
    assert by_svc_b["index"].status == "stopped_and_unrouted"
    saved_b = ReconcileState.load(state_b)
    assert saved_b.release_floor is not None
    assert saved_b.release_floor.suite_release_sha256 == lock_v2["suite_release_sha256"]
    assert "index" not in saved_b.last_known_good
    assert "index" not in saved_b.active_cutovers


def test_external_exposure_changes_and_revocation_reconcile_through_adapters(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, _pub = _make_release("v2026.12.1", seed=1)
    state_path = tmp_path / "controller-state.json"

    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    m_exposed_a = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    gateway={"slot": "chat-main", "pathPrefix": "/chat", "externalExposure": True},
                    external_exposure={"enabled": True, "ports": [8443], "hostname": "chat-a"},
                )
            ],
        )
    )
    m_exposed_b = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    gateway={"slot": "chat-main", "pathPrefix": "/chat", "externalExposure": True},
                    external_exposure={"enabled": True, "ports": [9443], "hostname": "chat-b"},
                )
            ],
        )
    )
    m_revoked = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    gateway={"slot": "chat-main", "pathPrefix": "/chat", "externalExposure": False},
                )
            ],
        )
    )

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    _seed_admitted_state(state_path, m_empty)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )

    # 1. Deploy with initial external exposure (ports=[8443], hostname=chat-a).
    app_a = sign_explicit_approval(
        previous_digest=str(m_empty["canonical_digest"]),
        candidate_digest=str(m_exposed_a["canonical_digest"]),
        source_revision=REV_1,
        approved_items=[
            {
                "kind": "ServiceDeployment",
                "name": "chat",
                "action": "added",
                "reasons": ["new_external_exposure"],
            }
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    rep_a = engine.reconcile(
        previous_manifest=m_empty,
        candidate_manifest=m_exposed_a,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
        explicit_approvals=app_a,
    )
    assert rep_a.status == "converged"
    expected_a = {
        "enabled": True,
        "gateway_external": True,
        "ports": [8443],
        "hostname": "chat-a",
    }
    assert dict(gw.candidate_routes["cand-chat-1"].external_exposure) == expected_a
    assert dict(komodo.converge_requests[-1].external_exposure) == expected_a
    assert gw.inspect_serving_route("chat").external_exposure == expected_a
    assert engine.state.last_known_good["chat"].external_exposure == expected_a

    # 2. Change exposed ports + hostname -> MUST NOT return up_to_date; reconciles gen 2!
    app_b = sign_explicit_approval(
        previous_digest=str(m_exposed_a["canonical_digest"]),
        candidate_digest=str(m_exposed_b["canonical_digest"]),
        source_revision=REV_2,
        approved_items=[
            {
                "kind": "ServiceDeployment",
                "name": "chat",
                "action": "modified",
                "reasons": ["new_external_exposure"],
            }
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    rep_b = engine.reconcile(
        previous_manifest=m_exposed_a,
        candidate_manifest=m_exposed_b,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        explicit_approvals=app_b,
    )
    assert rep_b.status == "converged"
    assert rep_b.outcomes[0].action == "converge"
    assert rep_b.outcomes[0].generation == 2
    expected_b = {
        "enabled": True,
        "gateway_external": True,
        "ports": [9443],
        "hostname": "chat-b",
    }
    assert dict(gw.candidate_routes["cand-chat-2"].external_exposure) == expected_b
    assert dict(komodo.converge_requests[-1].external_exposure) == expected_b
    assert gw.inspect_serving_route("chat").external_exposure == expected_b

    # 3. Revoke externalExposure (standing-admitted) -> MUST NOT return up_to_date; reconciles gen 3!
    rep_revoked = engine.reconcile(
        previous_manifest=m_exposed_b,
        candidate_manifest=m_revoked,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_revoked.status == "converged"
    assert rep_revoked.outcomes[0].action == "converge"
    assert rep_revoked.outcomes[0].generation == 3
    expected_revoked = {
        "enabled": False,
        "gateway_external": False,
        "ports": [],
        "hostname": None,
    }
    assert dict(gw.candidate_routes["cand-chat-3"].external_exposure) == expected_revoked
    assert dict(komodo.converge_requests[-1].external_exposure) == expected_revoked
    assert gw.inspect_serving_route("chat").external_exposure == expected_revoked
    assert ReconcileState.load(state_path).last_known_good["chat"].external_exposure == expected_revoked

    # 4. External drift on Gateway serving route exposure invalidates noop and repairs at gen 4!
    gw.serving_route_meta["chat"]["external_exposure"] = expected_b
    rep_repaired = engine.reconcile(
        previous_manifest=m_revoked,
        candidate_manifest=m_revoked,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_repaired.status == "converged"
    assert rep_repaired.outcomes[0].action == "converge"
    assert rep_repaired.outcomes[0].generation == 4
    assert gw.inspect_serving_route("chat").external_exposure == expected_revoked


@pytest.mark.parametrize(
    "bad_floor",
    [
        [],
        False,
        "bad",
        123,
        {},
        {
            "release_id": "v1",
            "suite_release_sha256": "a" * 64,
            "published_at": True,
            "git_commit": REV_1,
        },
        {
            "release_id": "v1",
            "suite_release_sha256": "a" * 64,
            "published_at": 1797500001,
            "git_commit": REV_1,
            "superseded_release_sha256s": "not-a-list",
        },
    ],
)
def test_reconcile_state_load_rejects_malformed_non_null_release_floor(
    tmp_path: Path,
    bad_floor: object,
) -> None:
    state_path = tmp_path / "bad-state.json"
    ReconcileState().save(state_path)
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    payload["release_floor"] = bad_floor
    state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(PlanError, match="invalid release_floor"):
        ReconcileState.load(state_path)


def test_candidate_route_staging_timeout_returns_per_service_outcome_and_continues_siblings(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )

    events: list[str] = []

    class _StageTimeoutGateway(FakeGatewayAdapter):
        def __init__(self, ev: list[str]) -> None:
            super().__init__(ev)
            self.timeout_stage_for: set[str] = set()

        def stage_candidate_route(self, spec: CandidateRouteSpec) -> str:
            if spec.service_name in self.timeout_stage_for:
                raise TimeoutError("gateway staging timed out")
            return super().stage_candidate_route(spec)

    gw = _StageTimeoutGateway(events)
    gw.timeout_stage_for.add("chat")
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=_admitted_state(manifest),
        state_path=tmp_path / "controller-state.json",
    )

    rep1 = engine.reconcile(
        previous_manifest=manifest,
        candidate_manifest=manifest,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep1.status == "partial_failure"
    by_svc_1 = {item.service_name: item for item in rep1.outcomes}
    assert by_svc_1["chat"].status == "gateway_timeout"
    assert by_svc_1["chat"].reason == "gateway-stage-candidate-timeout"
    assert by_svc_1["index"].status == "converged"
    assert engine.state.active_cutovers["chat"].phase == "staging_pending"
    assert engine.state.active_cutovers["chat"].staging_key
    assert (
        engine.state.active_cutovers["chat"].candidate_route_id
        == engine.state.active_cutovers["chat"].staging_key
    )

    # Once staging recovers, chat converges cleanly while index remains up_to_date.
    gw.timeout_stage_for.discard("chat")
    rep2 = engine.reconcile(
        previous_manifest=manifest,
        candidate_manifest=manifest,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep2.status == "converged"
    by_svc_2 = {item.service_name: item for item in rep2.outcomes}
    assert by_svc_2["chat"].status == "converged"
    assert by_svc_2["index"].status == "up_to_date"
    assert "chat" not in engine.state.active_cutovers


def test_load_git_anchored_manifest_ignores_inherited_git_repo_selectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rel_v1, lock_v1, _trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    target_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    decoy_manifest = {"decoy": True}

    def _init_repo(path: Path, content: dict[str, Any]) -> str:
        path.mkdir()
        subprocess.run(["git", "init", str(path)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
        (path / "fleet.json").write_text(json.dumps(content), encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "fleet.json"], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)
        return subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
        ).stdout.strip()

    target_repo = tmp_path / "target-knowledge"
    decoy_repo = tmp_path / "decoy-repo"
    target_rev = _init_repo(target_repo, target_manifest)
    _init_repo(decoy_repo, decoy_manifest)

    monkeypatch.setenv("GIT_DIR", str(decoy_repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy_repo))
    monkeypatch.setenv("GIT_INDEX_FILE", str(decoy_repo / ".git" / "index"))
    monkeypatch.setenv("GIT_COMMON_DIR", str(decoy_repo / ".git"))
    monkeypatch.setenv("GIT_OBJECT_DIRECTORY", str(decoy_repo / ".git" / "objects"))
    monkeypatch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", str(decoy_repo / ".git" / "objects"))
    monkeypatch.setenv("GIT_PREFIX", "subdir/")

    raw_bytes, resolved_rev = load_git_anchored_manifest(
        target_repo, revision=target_rev, manifest_path="fleet.json"
    )
    assert resolved_rev == target_rev
    assert json.loads(raw_bytes.decode("utf-8"))["canonical_digest"] == target_manifest["canonical_digest"]
    assert rel_v1["release_id"] == "v2026.12.1"


def test_komodo_converge_error_in_teardown_and_deletion_retains_state_and_continues_siblings(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)

    class _StopConvergeErrorKomodo(FakeKomodoAdapter):
        def __init__(self, ev: list[str], jdir: Path) -> None:
            super().__init__(ev, journal_dir=jdir)
            self.fail_stop_for: set[str] = set()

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
            if service_name in self.fail_stop_for:
                raise KomodoConvergeError("deterministic stop rejection")
            super().stop_service(
                service_name,
                machine=machine,
                resource=resource,
                preserve_volumes=preserve_volumes,
                workload_id=workload_id,
                stack_id=stack_id,
            )

    # Part A: Deterministic KomodoConvergeError during candidate teardown retains checkpoint
    # with teardown_pending=True, returns per-service recovery_pending, and sibling index converges!
    dir_a = tmp_path / "teardown_err"
    dir_a.mkdir()
    state_a = dir_a / "state.json"
    m_both = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    events_a: list[str] = []
    gw_a = FakeGatewayAdapter(events_a)
    komodo_a = _StopConvergeErrorKomodo(events_a, dir_a)
    komodo_a.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False, state_compatible=True, reason="candidate-not-ready"
    )
    komodo_a.fail_stop_for.add("chat")
    _seed_admitted_state(state_a, m_both)
    eng_a = ReconcileEngine(
        gateway=gw_a, komodo=komodo_a, journal_factory=_journal_factory(dir_a), state_path=state_a
    )
    rep_a1 = eng_a.reconcile(
        previous_manifest=m_both,
        candidate_manifest=m_both,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_a1.status == "partial_failure"
    by_svc_a1 = {item.service_name: item for item in rep_a1.outcomes}
    assert by_svc_a1["chat"].status == "recovery_pending"
    assert by_svc_a1["chat"].reason == "candidate-teardown-stop-failed-checkpoint-retained"
    assert by_svc_a1["index"].status == "converged"
    saved_a1 = ReconcileState.load(state_a)
    assert saved_a1.active_cutovers["chat"].teardown_pending is True

    komodo_a.readiness_overrides.pop("chat", None)
    komodo_a.fail_stop_for.discard("chat")
    rep_a2 = eng_a.reconcile(
        previous_manifest=m_both,
        candidate_manifest=m_both,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_a2.status == "converged"
    assert {item.service_name: item.status for item in rep_a2.outcomes} == {
        "chat": "converged",
        "index": "up_to_date",
    }

    # Part B: Deterministic KomodoConvergeError during deletion stop loop retains delete intent &
    # LKG, returns per-service recovery_pending, and independent sibling index still converges!
    dir_b = tmp_path / "delete_err"
    dir_b.mkdir()
    state_b = dir_b / "state.json"
    m_delete_chat_update_index = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "index",
                    service_ref="services/index",
                    machine="cde-1",
                    config={"logLevel": "debug"},
                )
            ],
        )
    )
    events_b: list[str] = []
    gw_b = FakeGatewayAdapter(events_b)
    komodo_b = _StopConvergeErrorKomodo(events_b, dir_b)
    _seed_admitted_state(state_b, m_both)
    eng_b = ReconcileEngine(
        gateway=gw_b, komodo=komodo_b, journal_factory=_journal_factory(dir_b), state_path=state_b
    )
    assert eng_b.reconcile(
        previous_manifest=m_both,
        candidate_manifest=m_both,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    ).status == "converged"

    komodo_b.fail_stop_for.add("chat")
    rep_b1 = eng_b.reconcile(
        previous_manifest=m_both,
        candidate_manifest=m_delete_chat_update_index,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_b1.status == "partial_failure"
    by_svc_b1 = {item.service_name: item for item in rep_b1.outcomes}
    assert by_svc_b1["chat"].action == "delete"
    assert by_svc_b1["chat"].status == "recovery_pending"
    assert by_svc_b1["chat"].reason == "komodo-stop-failed-left-unknown-for-recovery"
    assert by_svc_b1["index"].status == "converged"
    assert by_svc_b1["index"].generation == 2
    assert "chat" in ReconcileState.load(state_b).last_known_good

    # Once stop_service recovers, chat completes deletion cleanly while index stays up_to_date!
    komodo_b.fail_stop_for.discard("chat")
    rep_b2 = eng_b.reconcile(
        candidate_manifest=m_delete_chat_update_index,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_b2.status == "converged"
    by_svc_b2 = {item.service_name: item for item in rep_b2.outcomes}
    assert by_svc_b2["chat"].action == "delete"
    assert by_svc_b2["chat"].status == "stopped_and_unrouted"
    assert by_svc_b2["index"].status == "up_to_date"
    assert "chat" not in ReconcileState.load(state_b).last_known_good


def test_applied_staging_lost_response_deduplicates_retry_and_cleans_up_on_deletion(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    m_with_chat = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )

    class _ApplyThenLoseResponseGateway(FakeGatewayAdapter):
        def __init__(self, ev: list[str], *, expose_inspect: bool = True) -> None:
            super().__init__(ev)
            self.lose_response_for: set[str] = set()
            self._expose_inspect = expose_inspect

        def inspect_candidate_route(self, service_name: str, *, staging_key: str) -> str | None:
            if not self._expose_inspect:
                return None
            return super().inspect_candidate_route(service_name, staging_key=staging_key)

        def stage_candidate_route(self, spec: CandidateRouteSpec) -> str:
            route_id = super().stage_candidate_route(spec)
            if spec.service_name in self.lose_response_for:
                self.lose_response_for.remove(spec.service_name)
                raise TimeoutError("gateway applied staging but response was lost")
            return route_id

    # Part A: Gateway applies staging then loses response -> next pass DELETES chat ->
    # verify applied candidate route IS cleanly removed (both with and without inspect readback!).
    for idx, expose_inspect in enumerate((True, False)):
        sub = tmp_path / f"delete_case_{idx}"
        sub.mkdir()
        state_path = sub / "state.json"
        events: list[str] = []
        gw = _ApplyThenLoseResponseGateway(events, expose_inspect=expose_inspect)
        gw.lose_response_for.add("chat")
        komodo = FakeKomodoAdapter(events, journal_dir=sub)
        _seed_admitted_state(state_path, m_empty)
        eng1 = ReconcileEngine(
            gateway=gw, komodo=komodo, journal_factory=_journal_factory(sub), state_path=state_path
        )
        rep1 = eng1.reconcile(
            previous_manifest=m_empty,
            candidate_manifest=m_with_chat,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_1,
        )
        assert rep1.status == "partial_failure"
        assert rep1.outcomes[0].status == "gateway_timeout"
        assert len(gw.candidate_routes) == 1
        applied_route_id = next(iter(gw.candidate_routes))
        saved_1 = ReconcileState.load(state_path)
        cp = saved_1.active_cutovers["chat"]
        assert cp.phase == "staging_pending"
        assert cp.staging_key.startswith("route-chat-gen-1-")
        assert cp.candidate_route_id == cp.staging_key

        # Fresh engine reloads state from disk and deletes chat -> applied candidate route removed!
        eng2 = ReconcileEngine(
            gateway=gw, komodo=komodo, journal_factory=_journal_factory(sub), state_path=state_path
        )
        rep_del = eng2.reconcile(
            previous_manifest=m_with_chat,
            candidate_manifest=m_empty,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
        assert rep_del.status == "converged"
        assert rep_del.outcomes[0].action == "delete"
        assert rep_del.outcomes[0].status == "stopped_and_unrouted"
        assert gw.candidate_routes == {}
        assert ("chat", applied_route_id) in gw.removed_candidates
        assert "chat" not in ReconcileState.load(state_path).active_cutovers

    # Part B: Gateway applies staging then loses response -> next pass RETRIES same manifest ->
    # deduplicated by staging_key with ZERO duplicate routes and clean convergence!
    for idx, expose_inspect in enumerate((True, False)):
        sub = tmp_path / f"retry_case_{idx}"
        sub.mkdir()
        state_path = sub / "state.json"
        events = []
        gw = _ApplyThenLoseResponseGateway(events, expose_inspect=expose_inspect)
        gw.lose_response_for.add("chat")
        komodo = FakeKomodoAdapter(events, journal_dir=sub)
        _seed_admitted_state(state_path, m_empty)
        eng1 = ReconcileEngine(
            gateway=gw, komodo=komodo, journal_factory=_journal_factory(sub), state_path=state_path
        )
        rep1 = eng1.reconcile(
            previous_manifest=m_empty,
            candidate_manifest=m_with_chat,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_1,
        )
        assert rep1.outcomes[0].status == "gateway_timeout"
        assert len(gw.candidate_routes) == 1
        applied_route_id = next(iter(gw.candidate_routes))

        eng2 = ReconcileEngine(
            gateway=gw, komodo=komodo, journal_factory=_journal_factory(sub), state_path=state_path
        )
        rep2 = eng2.reconcile(
            candidate_manifest=m_with_chat,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_1,
        )
        assert rep2.status == "converged"
        assert rep2.outcomes[0].status == "converged"
        assert rep2.outcomes[0].generation == 1
        assert rep2.outcomes[0].candidate_route_id == applied_route_id
        assert len(gw.candidate_routes) == 1
        assert "chat" not in ReconcileState.load(state_path).active_cutovers


def test_depends_on_defers_dependents_until_prerequisite_healthy_serving_and_allows_healthy_predecessor(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    m_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc(
                    "index",
                    service_ref="services/index",
                    machine="cde-1",
                    depends_on=["chat"],
                ),
                _service_doc("dispatch", service_ref="services/dispatch", machine="cde-1"),
            ],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    state_path = tmp_path / "state.json"
    _seed_admitted_state(state_path, m_v1)
    engine = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=_journal_factory(tmp_path), state_path=state_path
    )

    # 1. Newly added chat fails readiness -> index (dependsOn: [chat]) is deferred ->
    # independent sibling dispatch still converges!
    komodo.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False, state_compatible=True, reason="candidate-not-ready"
    )
    rep1 = engine.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep1.status == "partial_failure"
    by_svc_1 = {item.service_name: item for item in rep1.outcomes}
    assert by_svc_1["chat"].status == "rolled_back_candidate"
    assert by_svc_1["index"].status == "deferred_dependency"
    assert "chat" in (by_svc_1["index"].reason or "")
    assert by_svc_1["dispatch"].status == "converged"
    assert not any(req.service_name == "index" for req in komodo.converge_requests)

    # 2. Once chat becomes ready, both chat and index converge, and Komodo receives depends_on!
    komodo.readiness_overrides.pop("chat", None)
    rep2 = engine.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep2.status == "converged"
    by_svc_2 = {item.service_name: item for item in rep2.outcomes}
    assert by_svc_2["chat"].status == "converged"
    assert by_svc_2["index"].status == "converged"
    assert by_svc_2["dispatch"].status == "up_to_date"
    index_reqs = [req for req in komodo.converge_requests if req.service_name == "index"]
    assert index_reqs[-1].depends_on == ("chat",)

    # 3. Existing healthy predecessor of chat satisfies index when chat's gen-2 upgrade fails!
    m_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    config={"mode": "canary"},
                ),
                _service_doc(
                    "index",
                    service_ref="services/index",
                    machine="cde-1",
                    config={"logLevel": "debug"},
                    depends_on=["chat"],
                ),
                _service_doc("dispatch", service_ref="services/dispatch", machine="cde-1"),
            ],
        )
    )
    komodo.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False, state_compatible=True, reason="gen2-candidate-not-ready"
    )
    rep3 = engine.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v2,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep3.status == "partial_failure"
    by_svc_3 = {item.service_name: item for item in rep3.outcomes}
    assert by_svc_3["chat"].status == "rolled_back_candidate"
    assert by_svc_3["index"].status == "converged"
    assert by_svc_3["index"].generation == 2
    assert by_svc_3["dispatch"].status == "up_to_date"


def test_named_secret_and_credential_binding_only_updates_change_digest_and_reach_adapters(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, _pub = _make_release("v2026.12.1", seed=1)
    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    m_bind_a = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    secrets={"API_TOKEN": "vault://fleet/chat/token"},
                    credentials={
                        "gatewayVaultBinding": "vault-bind-a",
                        "vaultRefs": {"primaryKey": "vault://fleet/chat/key"},
                    },
                )
            ],
        )
    )
    m_renamed_keys = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    secrets={"CHAT_API_TOKEN": "vault://fleet/chat/token"},
                    credentials={
                        "gatewayVaultBinding": "vault-bind-a",
                        "vaultRefs": {"activeKey": "vault://fleet/chat/key"},
                    },
                )
            ],
        )
    )
    m_gvb_only = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    secrets={"CHAT_API_TOKEN": "vault://fleet/chat/token"},
                    credentials={
                        "gatewayVaultBinding": "vault-bind-b",
                        "vaultRefs": {"activeKey": "vault://fleet/chat/key"},
                    },
                )
            ],
        )
    )

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    state_path = tmp_path / "state.json"
    _seed_admitted_state(state_path, m_empty)
    engine = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=_journal_factory(tmp_path), state_path=state_path
    )

    def _approve(
        prev_m: dict[str, Any], cand_m: dict[str, Any], action: str, rev: str
    ) -> dict[str, Any]:
        return sign_explicit_approval(
            previous_digest=str(prev_m["canonical_digest"]),
            candidate_digest=str(cand_m["canonical_digest"]),
            source_revision=rev,
            approved_items=[
                {
                    "kind": "ServiceDeployment",
                    "name": "chat",
                    "action": action,
                    "reasons": ["new_credential_grant"],
                }
            ],
            approver_key_id="suite-key",
            private_key_bytes=priv,
        )

    # 1. Initial deployment preserves exact named bindings in both Gateway and Komodo requests.
    rep1 = engine.reconcile(
        previous_manifest=m_empty,
        candidate_manifest=m_bind_a,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
        explicit_approvals=_approve(m_empty, m_bind_a, "added", REV_1),
    )
    assert rep1.status == "converged"
    assert rep1.outcomes[0].generation == 1
    digest_1 = engine.state.last_known_good["chat"].deployment_digest
    spec_1 = gw.candidate_routes[rep1.outcomes[0].candidate_route_id or ""]
    assert dict(spec_1.secret_bindings) == {"API_TOKEN": "vault://fleet/chat/token"}
    assert dict(spec_1.credential_bindings) == {
        "gatewayVaultBinding": "vault-bind-a",
        "vaultRefs": {"primaryKey": "vault://fleet/chat/key"},
    }
    assert dict(komodo.converge_requests[-1].secret_bindings) == {
        "API_TOKEN": "vault://fleet/chat/token"
    }
    assert dict(komodo.converge_requests[-1].credential_bindings) == {
        "gatewayVaultBinding": "vault-bind-a",
        "vaultRefs": {"primaryKey": "vault://fleet/chat/key"},
    }

    # 2. Renaming secrets & vaultRefs keys while keeping identical URIs MUST NOT return up_to_date!
    rep2 = engine.reconcile(
        previous_manifest=m_bind_a,
        candidate_manifest=m_renamed_keys,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        explicit_approvals=_approve(m_bind_a, m_renamed_keys, "modified", REV_2),
    )
    assert rep2.status == "converged"
    assert rep2.outcomes[0].status == "converged"
    assert rep2.outcomes[0].generation == 2
    digest_2 = engine.state.last_known_good["chat"].deployment_digest
    assert digest_2 != digest_1
    spec_2 = gw.candidate_routes[rep2.outcomes[0].candidate_route_id or ""]
    assert dict(spec_2.secret_bindings) == {"CHAT_API_TOKEN": "vault://fleet/chat/token"}
    assert dict(spec_2.credential_bindings) == {
        "gatewayVaultBinding": "vault-bind-a",
        "vaultRefs": {"activeKey": "vault://fleet/chat/key"},
    }
    assert dict(komodo.converge_requests[-1].secret_bindings) == {
        "CHAT_API_TOKEN": "vault://fleet/chat/token"
    }
    assert dict(komodo.converge_requests[-1].credential_bindings) == {
        "gatewayVaultBinding": "vault-bind-a",
        "vaultRefs": {"activeKey": "vault://fleet/chat/key"},
    }

    # 3. Changing ONLY credentials.gatewayVaultBinding MUST NOT return up_to_date!
    rep3 = engine.reconcile(
        previous_manifest=m_renamed_keys,
        candidate_manifest=m_gvb_only,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        explicit_approvals=_approve(m_renamed_keys, m_gvb_only, "modified", REV_2),
    )
    assert rep3.status == "converged"
    assert rep3.outcomes[0].status == "converged"
    assert rep3.outcomes[0].generation == 3
    digest_3 = engine.state.last_known_good["chat"].deployment_digest
    assert digest_3 != digest_2
    spec_3 = gw.candidate_routes[rep3.outcomes[0].candidate_route_id or ""]
    assert dict(spec_3.credential_bindings) == {
        "gatewayVaultBinding": "vault-bind-b",
        "vaultRefs": {"activeKey": "vault://fleet/chat/key"},
    }
    assert dict(komodo.converge_requests[-1].credential_bindings) == {
        "gatewayVaultBinding": "vault-bind-b",
        "vaultRefs": {"activeKey": "vault://fleet/chat/key"},
    }


def test_komodo_readback_timeout_in_deploy_and_delete_recovery_retains_state_and_continues_siblings(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    m_both = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    m_both_index_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc(
                    "index",
                    service_ref="services/index",
                    machine="cde-1",
                    config={"logLevel": "debug"},
                ),
            ],
        )
    )
    m_delete_chat_update_index = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "index",
                    service_ref="services/index",
                    machine="cde-1",
                    config={"logLevel": "debug"},
                )
            ],
        )
    )

    class _ReadbackTimeoutKomodo(FakeKomodoAdapter):
        def __init__(self, ev: list[str], jdir: Path) -> None:
            super().__init__(ev, journal_dir=jdir)
            self.timeout_inspect_for: set[str] = set()
            self.timeout_stop_for: set[str] = set()

        def inspect_resource(
            self,
            resource: str,
            *,
            machine: str,
            service_name: str,
            workload_id: str | None = None,
        ) -> LiveKomodoState:
            if service_name in self.timeout_inspect_for:
                raise KomodoTimeoutError("simulated Komodo readback timeout")
            return super().inspect_resource(
                resource, machine=machine, service_name=service_name, workload_id=workload_id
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
            if service_name in self.timeout_stop_for:
                raise KomodoTimeoutError("simulated Komodo stop timeout")
            super().stop_service(
                service_name,
                machine=machine,
                resource=resource,
                preserve_volumes=preserve_volumes,
                workload_id=workload_id,
                stack_id=stack_id,
            )

    # Part A: Deployment recovery Komodo readback timeout retains checkpoint + UNKNOWN journal,
    # returns recovery_pending for chat, and independent sibling index STILL converges!
    dir_a = tmp_path / "deploy_readback_timeout"
    dir_a.mkdir()
    state_a = dir_a / "state.json"
    events_a: list[str] = []
    gw_a = FakeGatewayAdapter(events_a)
    komodo_a = _ReadbackTimeoutKomodo(events_a, dir_a)
    komodo_a.timeout_services.add("chat")
    _seed_admitted_state(state_a, m_both)
    eng_a = ReconcileEngine(
        gateway=gw_a, komodo=komodo_a, journal_factory=_journal_factory(dir_a), state_path=state_a
    )
    rep_a1 = eng_a.reconcile(
        previous_manifest=m_both,
        candidate_manifest=m_both,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_a1.status == "partial_failure"
    assert {item.service_name: item.status for item in rep_a1.outcomes} == {
        "chat": "komodo_timeout",
        "index": "converged",
    }

    komodo_a.timeout_inspect_for.add("chat")
    rep_a2 = eng_a.reconcile(
        previous_manifest=m_both,
        candidate_manifest=m_both_index_v2,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_a2.status == "partial_failure"
    by_svc_a2 = {item.service_name: item for item in rep_a2.outcomes}
    assert by_svc_a2["chat"].status == "recovery_pending"
    assert "timeout" in (by_svc_a2["chat"].reason or "")
    assert by_svc_a2["index"].status == "converged"
    assert by_svc_a2["index"].generation == 2
    assert "chat" in ReconcileState.load(state_a).active_cutovers
    j_a = NodeJournal(
        dir_a / "cde-1.sqlite3",
        authority="fleet-controller",
        installation="controller",
        target="cde-1",
        existing_only=True,
    )
    rec_a = cast(Any, j_a).inspect_named_external(resource="cde-1.chat-stack")
    assert rec_a is not None and rec_a.to_dict()["status"] == "unknown"

    # Once readback recovers, chat settles and converges while index remains up_to_date.
    komodo_a.timeout_inspect_for.discard("chat")
    rep_a3 = eng_a.reconcile(
        candidate_manifest=m_both_index_v2,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_a3.status == "converged"
    assert {item.service_name: item.status for item in rep_a3.outcomes} == {
        "chat": "converged",
        "index": "up_to_date",
    }

    # Part B: Deletion recovery Komodo readback timeout (reconciler_deletion.py:126-128) retains
    # LKG + UNKNOWN delete journal, returns recovery_pending for chat, and sibling index converges!
    dir_b = tmp_path / "delete_readback_timeout"
    dir_b.mkdir()
    state_b = dir_b / "state.json"
    events_b: list[str] = []
    gw_b = FakeGatewayAdapter(events_b)
    komodo_b = _ReadbackTimeoutKomodo(events_b, dir_b)
    _seed_admitted_state(state_b, m_both)
    eng_b = ReconcileEngine(
        gateway=gw_b, komodo=komodo_b, journal_factory=_journal_factory(dir_b), state_path=state_b
    )
    assert eng_b.reconcile(
        previous_manifest=m_both,
        candidate_manifest=m_both,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    ).status == "converged"

    # First deletion attempt times out during stop_service -> leaves UNKNOWN delete intent + LKG.
    komodo_b.timeout_stop_for.add("chat")
    rep_b1 = eng_b.reconcile(
        previous_manifest=m_both,
        candidate_manifest=m_delete_chat_update_index,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_b1.status == "partial_failure"
    by_svc_b1 = {item.service_name: item for item in rep_b1.outcomes}
    assert by_svc_b1["chat"].action == "delete"
    assert by_svc_b1["chat"].status == "komodo_timeout"
    assert by_svc_b1["index"].status == "converged"

    # Next pass: Komodo readback times out during chat deletion recovery while index upgrades again!
    m_delete_chat_update_index_v3 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "index",
                    service_ref="services/index",
                    machine="cde-1",
                    config={"logLevel": "trace"},
                )
            ],
        )
    )
    komodo_b.timeout_stop_for.discard("chat")
    komodo_b.timeout_inspect_for.add("chat")
    rep_b2 = eng_b.reconcile(
        candidate_manifest=m_delete_chat_update_index_v3,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_b2.status == "partial_failure"
    by_svc_b2 = {item.service_name: item for item in rep_b2.outcomes}
    assert by_svc_b2["chat"].action == "delete"
    assert by_svc_b2["chat"].status == "recovery_pending"
    assert "timeout" in (by_svc_b2["chat"].reason or "")
    assert by_svc_b2["index"].status == "converged"
    assert by_svc_b2["index"].generation == 3
    assert "chat" in ReconcileState.load(state_b).last_known_good
    j_b = NodeJournal(
        dir_b / "cde-1.sqlite3",
        authority="fleet-controller",
        installation="controller",
        target="cde-1",
        existing_only=True,
    )
    rec_b = cast(Any, j_b).inspect_named_external(resource="cde-1.chat-stack")
    assert rec_b is not None and rec_b.to_dict()["status"] == "unknown"

    # Once readback recovers, chat deletion completes cleanly and index stays up_to_date!
    komodo_b.timeout_inspect_for.discard("chat")
    rep_b3 = eng_b.reconcile(
        candidate_manifest=m_delete_chat_update_index_v3,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_b3.status == "converged"
    by_svc_b3 = {item.service_name: item for item in rep_b3.outcomes}
    assert by_svc_b3["chat"].action == "delete"
    assert by_svc_b3["chat"].status == "stopped_and_unrouted"
    assert by_svc_b3["index"].status == "up_to_date"
    assert "chat" not in ReconcileState.load(state_b).last_known_good


def test_run_cli_reconcile_propagates_custom_authority_from_adapter_bundle(tmp_path: Path) -> None:
    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    m_deploy = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    deploy_path = tmp_path / "manifest-deploy.json"
    empty_path = tmp_path / "manifest-empty.json"
    release_path = tmp_path / "suite-release.json"
    lock_path = tmp_path / "suite-release.lock.json"
    pubkey_path = tmp_path / "trusted-keys.json"
    journal_dir = tmp_path / "journals"
    deploy_path.write_text(json.dumps(m_deploy), encoding="utf-8")
    empty_path.write_text(json.dumps(m_empty), encoding="utf-8")
    release_path.write_text(json.dumps(rel_v1), encoding="utf-8")
    lock_path.write_text(json.dumps(lock_v1), encoding="utf-8")
    pubkey_path.write_text(json.dumps(trusted), encoding="utf-8")

    custom_authority = "custom-controller"
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=journal_dir, authority=custom_authority)
    bundle = bind_reconcile_adapters(
        gateway=gw,
        komodo=komodo,
        journal_dir=journal_dir,
        authority=custom_authority,
    )
    assert bundle.authority == custom_authority
    assert bundle.state_path is not None
    _seed_admitted_state(bundle.state_path, m_empty)

    def _read_json(path: Path, _label: str) -> object:
        return json.loads(path.read_text(encoding="utf-8"))

    def _cli_args(*, manifest_path: Path, previous_path: Path | None) -> SimpleNamespace:
        return SimpleNamespace(
            dry_run=False,
            manifest_revision=REV_1,
            source_revision=None,
            manifest_repo=None,
            manifest_path=None,
            manifest=manifest_path,
            previous=previous_path,
            release=release_path,
            lock=lock_path,
            pubkey=pubkey_path,
            approver_pubkey=None,
            approvals=None,
            rollback_approval=None,
            override_compat=None,
            state_file=None,
            journal=None,
            dirty=False,
        )

    rep_deploy = run_cli_reconcile(
        _cli_args(manifest_path=deploy_path, previous_path=empty_path),
        read_json=_read_json,
        adapter_bundle=bundle,
    )
    assert rep_deploy["status"] == "converged"
    outcomes = cast(list[dict[str, Any]], rep_deploy["outcomes"])
    assert outcomes[0]["status"] == "converged"
    assert komodo.saw_unknown_journal_before_converge["chat"] is True

    journal = NodeJournal(
        journal_dir / "cde-1.sqlite3",
        authority=custom_authority,
        installation="controller",
        target="cde-1",
        existing_only=True,
    )
    rec = cast(Any, journal).inspect_named_external(resource="cde-1.chat-stack")
    assert rec is not None and rec.to_dict()["status"] == "succeeded"
    assert rec.to_dict()["authority"] == custom_authority

    # Deletion via run_cli_reconcile also uses bundle.authority cleanly.
    rep_delete = run_cli_reconcile(
        _cli_args(manifest_path=empty_path, previous_path=deploy_path),
        read_json=_read_json,
        adapter_bundle=bundle,
    )
    assert rep_delete["status"] == "converged"
    del_outcomes = cast(list[dict[str, Any]], rep_delete["outcomes"])
    assert del_outcomes[0]["action"] == "delete"
    assert del_outcomes[0]["status"] == "stopped_and_unrouted"
    rec_del = cast(Any, journal).inspect_named_external(resource="cde-1.chat-stack")
    assert rec_del is not None and rec_del.to_dict()["authority"] == custom_authority


def test_release_floor_round_trips_beyond_256_releases_and_preserves_rollback_protection(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "controller-state.json"
    state = ReconcileState()
    base_ts = 1797500000

    def _verified(idx: int, *, published_at: int | None = None, tag: str = "rel") -> VerifiedSuiteRelease:
        sha = f"{idx:064x}"
        ts = base_ts + idx if published_at is None else published_at
        return VerifiedSuiteRelease(
            release_id=f"{tag}-{idx}",
            git_commit=REV_2,
            published_at=ts,
            payload_sha256=sha,
            document_sha256=sha,
            signer_key_id="suite-key",
            host_apps={},
            services={},
            raw={},
        )

    # Advance through 300 sequential releases (> MAX_ITEMS = 256) and round-trip save/load.
    first_release = _verified(1)
    for idx in range(1, 301):
        rel = _verified(idx)
        assert advance_release_floor_metadata(
            state,
            release_id=rel.release_id,
            suite_release_sha256=rel.document_sha256,
            published_at=rel.published_at,
            git_commit=rel.git_commit,
            approved_rollback=False,
        )
        if idx in (257, 300):
            state.save(state_path)
            state = ReconcileState.load(state_path)

    assert state.release_floor is not None
    assert state.release_floor.suite_release_sha256 == _verified(300).document_sha256
    assert state.release_floor.published_at == base_ts + 300
    assert len(state.release_floor.superseded_release_sha256s) == MAX_ITEMS

    # Earliest release #1 (evicted from superseded list) is STILL rejected by published_at floor!
    with pytest.raises(PlanError, match="release_floor"):
        check_release_floor(
            state,
            first_release,
            source_revision=REV_2,
            rollback_approval=None,
            trusted_approver_keys={"suite-key": "unused"},
        )
    # Recent release #299 and a same-timestamp release at t=base_ts+300 are also rejected.
    for blocked in (_verified(299), _verified(999, published_at=base_ts + 300, tag="same-ts")):
        with pytest.raises(PlanError, match="release_floor"):
            check_release_floor(
                state,
                blocked,
                source_revision=REV_2,
                rollback_approval=None,
                trusted_approver_keys={"suite-key": "unused"},
            )

    # Rolled-back higher-timestamp release is retained over strictly older timestamps across >256 advances.
    high_rel = _verified(1000, published_at=base_ts + 900, tag="high")
    assert advance_release_floor_metadata(
        state,
        release_id=high_rel.release_id,
        suite_release_sha256=high_rel.document_sha256,
        published_at=high_rel.published_at,
        git_commit=high_rel.git_commit,
        approved_rollback=False,
    )
    low_rel = _verified(301, published_at=base_ts + 301, tag="rollback-target")
    assert advance_release_floor_metadata(
        state,
        release_id=low_rel.release_id,
        suite_release_sha256=low_rel.document_sha256,
        published_at=low_rel.published_at,
        git_commit=low_rel.git_commit,
        approved_rollback=True,
    )
    for idx in range(302, 572):
        step_rel = _verified(idx, published_at=base_ts + idx)
        assert advance_release_floor_metadata(
            state,
            release_id=step_rel.release_id,
            suite_release_sha256=step_rel.document_sha256,
            published_at=step_rel.published_at,
            git_commit=step_rel.git_commit,
            approved_rollback=True,
        )
    state.save(state_path)
    reloaded = ReconcileState.load(state_path)
    assert reloaded.release_floor is not None
    assert reloaded.release_floor.effective_high_water_published_at == base_ts + 900
    assert len(reloaded.release_floor.superseded_release_sha256s) == MAX_ITEMS
    assert high_rel.document_sha256 in reloaded.release_floor.superseded_release_sha256s
    with pytest.raises(PlanError, match="release_floor"):
        check_release_floor(
            reloaded,
            high_rel,
            source_revision=REV_2,
            rollback_approval=None,
            trusted_approver_keys={"suite-key": "unused"},
        )

    # Consistent persistence bounds reject > MAX_ITEMS directly on ReleaseFloor construction too.
    with pytest.raises(PlanError, match="invalid release_floor"):
        ReleaseFloor(
            release_id="oversized",
            suite_release_sha256="f" * 64,
            published_at=base_ts + 999,
            git_commit=REV_2,
            superseded_release_sha256s=tuple(f"{i:064x}" for i in range(MAX_ITEMS + 1)),
        )


def test_verified_candidate_retry_rechecks_readiness_before_flip_and_preserves_predecessor(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    rel_v3, lock_v3, _, _, _ = _make_release("v2026.12.3", seed=3, priv_key=priv, pub_b64=pub_b64)
    state_path = tmp_path / "controller-state.json"

    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    m_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_v3 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v3["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )

    events: list[str] = []

    class _ConfigurableFlipTimeoutGateway(FakeGatewayAdapter):
        def __init__(self, log: list[str]) -> None:
            super().__init__(log)
            self.timeout_before_apply = False
            self.timeout_after_apply = False

        def flip_serving_route(
            self,
            service_name: str,
            *,
            candidate_route_id: str,
            generation: int,
            slot: str,
            path_prefix: str,
        ) -> str:
            if self.timeout_before_apply:
                self.timeout_before_apply = False
                self.events.append(f"gateway.flip_timeout_before_apply:{service_name}:g{generation}")
                raise TimeoutError("flip timed out before applying")
            if self.timeout_after_apply:
                self.timeout_after_apply = False
                super().flip_serving_route(
                    service_name,
                    candidate_route_id=candidate_route_id,
                    generation=generation,
                    slot=slot,
                    path_prefix=path_prefix,
                )
                raise TimeoutError("flip applied but response lost")
            return super().flip_serving_route(
                service_name,
                candidate_route_id=candidate_route_id,
                generation=generation,
                slot=slot,
                path_prefix=path_prefix,
            )

    class _RecheckKomodo(FakeKomodoAdapter):
        def __init__(self, log: list[str], *, journal_dir: Path) -> None:
            super().__init__(log, journal_dir=journal_dir)
            self.timeout_next_readiness = False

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
            if self.timeout_next_readiness:
                self.timeout_next_readiness = False
                self.events.append(f"komodo.readiness_timeout:{service_name}")
                raise TimeoutError("candidate readiness probe timed out")
            return super().verify_candidate_readiness(
                service_name,
                machine=machine,
                resource=resource,
                stack_id=stack_id,
                expected_image=expected_image,
                expected_state_schema=expected_state_schema,
                compatible_from=compatible_from,
            )

    gw = _ConfigurableFlipTimeoutGateway(events)
    komodo = _RecheckKomodo(events, journal_dir=tmp_path)
    _seed_admitted_state(state_path, m_empty)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )

    # 1. Converge healthy v1 predecessor (gen 1).
    rep_v1 = engine.reconcile(
        previous_manifest=m_empty,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_v1.status == "converged"
    g1_workload = engine.state.last_known_good["chat"].workload_id
    assert gw.serving_routes["chat"] == ("serving-chat-g1", 1)

    # 2. Roll out v2 (gen 2): flip_serving_route times out BEFORE applying!
    gw.timeout_before_apply = True
    rep_flip_to = engine.reconcile(
        previous_manifest=m_v1,
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_flip_to.status == "partial_failure"
    assert rep_flip_to.outcomes[0].status == "gateway_timeout"
    assert engine.state.active_cutovers["chat"].phase == "verified_candidate"
    g2_workload = engine.state.active_cutovers["chat"].candidate_workload_id
    assert gw.serving_routes["chat"] == ("serving-chat-g1", 1)

    # 3a. Readiness recheck timeout retains checkpoint and does NOT flip or stop predecessor.
    komodo.timeout_next_readiness = True
    events.clear()
    rep_rto = engine.reconcile(
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_rto.status == "partial_failure"
    assert rep_rto.outcomes[0].status == "readiness_timeout"
    assert rep_rto.outcomes[0].resumed_from_phase == "verified_candidate"
    assert engine.state.active_cutovers["chat"].phase == "verified_candidate"
    assert gw.serving_routes["chat"] == ("serving-chat-g1", 1)
    assert not any(ev.startswith("gateway.flip_serving:") for ev in events)

    # 3b. Candidate becomes UNHEALTHY before the next pass -> retry detects it, tears down gen 2,
    # NEVER flips serving route, and keeps healthy gen 1 predecessor serving!
    g2_live = komodo.live_state[g2_workload]
    komodo.live_state[g2_workload] = LiveKomodoState(
        exists=g2_live.exists,
        stack_id=g2_live.stack_id,
        workload_id=g2_live.workload_id,
        operation_id=g2_live.operation_id,
        deployment_digest=g2_live.deployment_digest,
        running_image=g2_live.running_image,
        running_image_digest=g2_live.running_image_digest,
        generation=g2_live.generation,
        auto_update_enabled=False,
        healthy=False,
        state_schema_version=g2_live.state_schema_version,
    )
    events.clear()
    rep_unhealthy = engine.reconcile(
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_unhealthy.status == "partial_failure"
    assert rep_unhealthy.outcomes[0].status == "rolled_back_candidate"
    assert rep_unhealthy.outcomes[0].resumed_from_phase == "verified_candidate"
    assert rep_unhealthy.outcomes[0].reason == "candidate-unhealthy"
    assert "komodo.readiness:chat" in events
    assert not any(ev.startswith("gateway.flip_serving:") for ev in events)
    assert ("chat", "cde-1", g2_workload, True) in komodo.stopped_services
    assert all(wid != g1_workload for _, _, wid, _ in komodo.stopped_services)
    assert gw.serving_routes["chat"] == ("serving-chat-g1", 1)
    assert engine.state.last_known_good["chat"].workload_id == g1_workload
    assert "chat" not in engine.state.active_cutovers

    # 3c. State incompatibility on verified_candidate retry also tears down candidate cleanly.
    gw.timeout_before_apply = True
    rep_flip_to2 = engine.reconcile(
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_flip_to2.outcomes[0].status == "gateway_timeout"
    g3_workload = engine.state.active_cutovers["chat"].candidate_workload_id
    komodo.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=True, state_compatible=False, observed_state_schema=99, reason="schema-drift"
    )
    events.clear()
    rep_incompat = engine.reconcile(
        candidate_manifest=m_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_incompat.outcomes[0].status == "rolled_back_candidate"
    assert rep_incompat.outcomes[0].reason == "schema-drift"
    assert not any(ev.startswith("gateway.flip_serving:") for ev in events)
    assert ("chat", "cde-1", g3_workload, True) in komodo.stopped_services
    assert gw.serving_routes["chat"] == ("serving-chat-g1", 1)
    assert engine.state.last_known_good["chat"].workload_id == g1_workload
    komodo.readiness_overrides.clear()

    # 4. Already-applied flip (lost response) STILL recovers & promotes even if readiness override fails!
    gw.timeout_after_apply = True
    rep_lost = engine.reconcile(
        candidate_manifest=m_v3,
        suite_release=rel_v3,
        suite_release_lock=lock_v3,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_lost.outcomes[0].status == "gateway_timeout"
    assert engine.state.active_cutovers["chat"].phase == "verified_candidate"
    g4_workload = engine.state.active_cutovers["chat"].candidate_workload_id
    assert gw.serving_routes["chat"] == ("serving-chat-g4", 4)

    komodo.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False, state_compatible=True, reason="transient-post-flip-probe"
    )
    events.clear()
    rep_promoted = engine.reconcile(
        candidate_manifest=m_v3,
        suite_release=rel_v3,
        suite_release_lock=lock_v3,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_promoted.status == "converged"
    assert rep_promoted.outcomes[0].resumed_from_phase == "verified_candidate"
    assert "komodo.readiness:chat" not in events
    assert engine.state.last_known_good["chat"].workload_id == g4_workload
    assert ("chat", "cde-1", g1_workload, True) in komodo.stopped_services


def test_live_admission_baseline_enforces_durable_admitted_manifest_digest(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, _pub = _make_release("v2026.12.1", seed=1)
    state_path = tmp_path / "controller-state.json"

    m_base = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_cfg = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    config={"logLevel": "debug"},
                )
            ],
        )
    )
    m_elevated = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    gateway={"slot": "chat-main", "pathPrefix": "/chat", "externalExposure": True},
                    secrets={"api_token": "vault://fleet/chat/token"},
                )
            ],
        )
    )

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    jfactory = _journal_factory(tmp_path)

    # (a) Fresh bootstrap with NO durable admitted manifest: passing candidate as previous_manifest
    # to hide elevated exposure/Vault grants MUST fail closed before any mutations!
    fresh_engine = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jfactory, state_path=state_path
    )
    with pytest.raises(PlanError, match="cannot supply previous_manifest"):
        fresh_engine.reconcile(
            previous_manifest=m_elevated,
            candidate_manifest=m_elevated,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_1,
        )
    assert events == []

    # (b) Genuine bootstrap with previous_manifest=None blocks without signed approval and does NOT
    # persist admitted_manifest_digest; with Ed25519-signed bootstrap approval it converges & persists!
    blocked_boot = fresh_engine.reconcile(
        candidate_manifest=m_base,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert blocked_boot.status == "blocked_admission"
    assert fresh_engine.state.admitted_manifest_digest is None
    assert events == []

    boot_approval = sign_explicit_approval(
        previous_digest=None,
        candidate_digest=str(m_base["canonical_digest"]),
        source_revision=REV_1,
        approved_items=[
            {
                "kind": "Fleet",
                "name": "canary-fleet",
                "action": "added",
                "reasons": ["fleet_control_plane_change"],
            },
            {
                "kind": "Machine",
                "name": "cde-1",
                "action": "added",
                "reasons": ["new_machine_enrollment"],
            },
            {
                "kind": "Machine",
                "name": "cde-2",
                "action": "added",
                "reasons": ["new_machine_enrollment"],
            },
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    rep_boot = fresh_engine.reconcile(
        candidate_manifest=m_base,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
        explicit_approvals=boot_approval,
    )
    assert rep_boot.status == "converged"
    assert rep_boot.admission_status == "admitted_explicit"
    persisted = ReconcileState.load(state_path)
    assert persisted.admitted_manifest_digest == m_base["canonical_digest"]
    assert persisted.admitted_manifest is not None
    assert persisted.admitted_manifest["canonical_digest"] == m_base["canonical_digest"]

    # (c) Post-bootstrap: omitting previous_manifest derives baseline from durable state and blocks
    # unapproved elevated exposure + Vault grants WITHOUT advancing admitted_manifest_digest!
    events.clear()
    reloaded = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jfactory, state_path=state_path
    )
    blocked_elev = reloaded.reconcile(
        candidate_manifest=m_elevated,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert blocked_elev.status == "blocked_admission"
    assert "new_external_exposure" in (blocked_elev.reason or "")
    assert "new_credential_grant" in (blocked_elev.reason or "")
    assert events == []
    assert ReconcileState.load(state_path).admitted_manifest_digest == m_base["canonical_digest"]

    # (d) Tampered/advanced previous_manifest (e.g., driver advancing --previous after rejected pass)
    # MUST fail closed against durable admitted_manifest_digest!
    with pytest.raises(PlanError, match="admitted_manifest_digest"):
        reloaded.reconcile(
            previous_manifest=m_elevated,
            candidate_manifest=m_elevated,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert events == []

    # (e) Standing-policy config update with omitted previous_manifest derives baseline & advances digest.
    rep_cfg = reloaded.reconcile(
        candidate_manifest=m_cfg,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_cfg.status == "converged"
    assert ReconcileState.load(state_path).admitted_manifest_digest == m_cfg["canonical_digest"]

    # (f) Digest-only state without snapshot fails closed when previous_manifest is omitted.
    digest_dir = tmp_path / "digest-only"
    digest_dir.mkdir()
    digest_only_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(digest_dir),
        state=ReconcileState(admitted_manifest_digest=str(m_cfg["canonical_digest"])),
        state_path=digest_dir / "controller-state.json",
    )
    with pytest.raises(PlanError, match="admitted_manifest_digest"):
        digest_only_engine.reconcile(
            candidate_manifest=m_cfg,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )


def test_release_floor_high_water_mark_rejects_evicted_release_after_rollback_beyond_256(
    tmp_path: Path,
) -> None:
    _rel, _lock, trusted, priv, _pub = _make_release("v2026.12.1", seed=1)
    state_path = tmp_path / "controller-state.json"
    state = ReconcileState()
    base_ts = 1797500000

    def _verified(idx: int) -> VerifiedSuiteRelease:
        sha = f"{idx:064x}"
        return VerifiedSuiteRelease(
            release_id=f"rel-{idx}",
            git_commit=REV_2,
            published_at=base_ts + idx,
            payload_sha256=sha,
            document_sha256=sha,
            signer_key_id="suite-key",
            host_apps={},
            services={},
            raw={},
        )

    # 1. Advance sequentially through R1..R300 (> MAX_ITEMS = 256).
    for idx in range(1, 301):
        rel = _verified(idx)
        assert advance_release_floor_metadata(
            state,
            release_id=rel.release_id,
            suite_release_sha256=rel.document_sha256,
            published_at=rel.published_at,
            git_commit=rel.git_commit,
            approved_rollback=False,
        )
    assert state.release_floor is not None
    assert state.release_floor.effective_high_water_published_at == base_ts + 300

    # 2. Approved rollback from R300 -> R1 (evicts R44 from the 256-entry superseded slice).
    r1 = _verified(1)
    r44 = _verified(44)
    r300 = _verified(300)
    r301 = _verified(301)
    rb_to_r1 = sign_rollback_approval(
        from_release_sha256=r300.document_sha256,
        to_release_sha256=r1.document_sha256,
        source_revision=REV_2,
        reason="approved rollback R300 -> R1",
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    assert (
        check_release_floor(
            state,
            r1,
            source_revision=REV_2,
            rollback_approval=rb_to_r1,
            trusted_approver_keys=trusted,
        )
        is True
    )
    assert advance_release_floor_metadata(
        state,
        release_id=r1.release_id,
        suite_release_sha256=r1.document_sha256,
        published_at=r1.published_at,
        git_commit=r1.git_commit,
        approved_rollback=True,
    )
    state.save(state_path)
    reloaded = ReconcileState.load(state_path)
    assert reloaded.release_floor is not None
    assert reloaded.release_floor.suite_release_sha256 == r1.document_sha256
    assert reloaded.release_floor.published_at == base_ts + 1
    assert reloaded.release_floor.effective_high_water_published_at == base_ts + 300
    assert r44.document_sha256 not in reloaded.release_floor.superseded_release_sha256s

    # 3. Attempting R44 (published_at > R1, evicted from superseded) WITHOUT rollback approval
    # MUST be rejected fail-closed by monotonic high_water_published_at!
    with pytest.raises(PlanError, match="release_floor"):
        check_release_floor(
            reloaded,
            r44,
            source_revision=REV_2,
            rollback_approval=None,
            trusted_approver_keys=trusted,
        )
    # R300 (equal to high_water_published_at) is ALSO rejected without rollback approval.
    with pytest.raises(PlanError, match="release_floor"):
        check_release_floor(
            reloaded,
            r300,
            source_revision=REV_2,
            rollback_approval=None,
            trusted_approver_keys=trusted,
        )
    # Active serving R1 is allowed without another approval.
    assert (
        check_release_floor(
            reloaded,
            r1,
            source_revision=REV_2,
            rollback_approval=None,
            trusted_approver_keys=trusted,
        )
        is False
    )

    # 4. Explicit signed approval bound to (R1 -> R44) succeeds while keeping high_water at 300.
    rb_to_r44 = sign_rollback_approval(
        from_release_sha256=r1.document_sha256,
        to_release_sha256=r44.document_sha256,
        source_revision=REV_2,
        reason="approved transition R1 -> R44",
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    assert (
        check_release_floor(
            reloaded,
            r44,
            source_revision=REV_2,
            rollback_approval=rb_to_r44,
            trusted_approver_keys=trusted,
        )
        is True
    )
    assert advance_release_floor_metadata(
        reloaded,
        release_id=r44.release_id,
        suite_release_sha256=r44.document_sha256,
        published_at=r44.published_at,
        git_commit=r44.git_commit,
        approved_rollback=True,
    )
    assert reloaded.release_floor.effective_high_water_published_at == base_ts + 300

    # 5. Strictly newer forward release R301 (> high_water_published_at) advances without approval.
    assert (
        check_release_floor(
            reloaded,
            r301,
            source_revision=REV_2,
            rollback_approval=None,
            trusted_approver_keys=trusted,
        )
        is False
    )
    assert advance_release_floor_metadata(
        reloaded,
        release_id=r301.release_id,
        suite_release_sha256=r301.document_sha256,
        published_at=r301.published_at,
        git_commit=r301.git_commit,
        approved_rollback=False,
    )
    assert reloaded.release_floor.effective_high_water_published_at == base_ts + 301


def test_override_readiness_probe_only_change_updates_desired_digest_and_reconciles(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, _pub = _make_release("v2026.12.1", seed=1)
    override_digest = "sha256:" + "8" * 64
    override_image = f"ghcr.io/copilot-extensions/agent-dispatch-service@{override_digest}"

    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    m_override = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "dispatch",
                    service_ref="services/dispatch",
                    machine="cde-1",
                    image=override_image,
                )
            ],
        )
    )
    override_approval = sign_explicit_approval(
        previous_digest=str(m_empty["canonical_digest"]),
        candidate_digest=str(m_override["canonical_digest"]),
        source_revision=REV_1,
        approved_items=[
            {
                "kind": "ServiceDeployment",
                "name": "dispatch",
                "action": "added",
                "reasons": ["unapproved_image_override"],
            }
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    probe_v1 = {
        "type": "exec",
        "auth_required": False,
        "command": ["curl", "-f", "http://127.0.0.1:8080/healthz"],
        "interval_seconds": 10,
        "timeout_seconds": 3,
        "start_period_seconds": 10,
        "retries": 3,
    }
    probe_v2_cmd = {
        "type": "exec",
        "auth_required": False,
        "command": ["curl", "-f", "http://127.0.0.1:8080/readyz"],
        "interval_seconds": 10,
        "timeout_seconds": 3,
        "start_period_seconds": 10,
        "retries": 3,
    }
    probe_v3_timing = {
        "type": "exec",
        "auth_required": False,
        "command": ["curl", "-f", "http://127.0.0.1:8080/readyz"],
        "interval_seconds": 5,
        "timeout_seconds": 8,
        "start_period_seconds": 10,
        "retries": 3,
    }

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=_admitted_state(m_empty),
        state_path=tmp_path / "controller-state.json",
    )

    # 1. Converge gen 1 with probe_v1.
    rep1 = engine.reconcile(
        previous_manifest=m_empty,
        candidate_manifest=m_override,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
        explicit_approvals=override_approval,
        override_compatibility={
            override_digest: OverrideCompatibilityEvidence(
                image_digest=override_digest,
                state_schema_version=2,
                compatible_from=1,
                service_ref="services/dispatch",
                readiness_probe=probe_v1,
            )
        },
    )
    assert rep1.status == "converged"
    assert rep1.outcomes[0].generation == 1
    digest_1 = engine.state.last_known_good["dispatch"].deployment_digest
    assert komodo.converge_requests[-1].readiness_probe == probe_v1

    # 2. Same override readiness_probe -> up_to_date no-op.
    rep_noop = engine.reconcile(
        candidate_manifest=m_override,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
        override_compatibility={
            override_digest: OverrideCompatibilityEvidence(
                image_digest=override_digest,
                state_schema_version=2,
                compatible_from=1,
                service_ref="services/dispatch",
                readiness_probe=probe_v1,
            )
        },
    )
    assert rep_noop.outcomes[0].status == "up_to_date"

    # 3. Changing ONLY readiness_probe command MUST change desired_digest and converge gen 2!
    rep2 = engine.reconcile(
        candidate_manifest=m_override,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        override_compatibility={
            override_digest: OverrideCompatibilityEvidence(
                image_digest=override_digest,
                state_schema_version=2,
                compatible_from=1,
                service_ref="services/dispatch",
                readiness_probe=probe_v2_cmd,
            )
        },
    )
    assert rep2.status == "converged"
    assert rep2.outcomes[0].status == "converged"
    assert rep2.outcomes[0].generation == 2
    digest_2 = engine.state.last_known_good["dispatch"].deployment_digest
    assert digest_2 != digest_1
    assert komodo.converge_requests[-1].readiness_probe == probe_v2_cmd

    # 4. Changing ONLY readiness_probe timing MUST change desired_digest and converge gen 3!
    rep3 = engine.reconcile(
        candidate_manifest=m_override,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        override_compatibility={
            override_digest: OverrideCompatibilityEvidence(
                image_digest=override_digest,
                state_schema_version=2,
                compatible_from=1,
                service_ref="services/dispatch",
                readiness_probe=probe_v3_timing,
            )
        },
    )
    assert rep3.status == "converged"
    assert rep3.outcomes[0].status == "converged"
    assert rep3.outcomes[0].generation == 3
    digest_3 = engine.state.last_known_good["dispatch"].deployment_digest
    assert digest_3 != digest_2
    assert komodo.converge_requests[-1].readiness_probe == probe_v3_timing


def test_long_104_char_deployment_and_machine_names_bound_all_derived_ids_across_lifecycle(
    tmp_path: Path,
) -> None:
    from fleet_manager.manifest_compiler import MANIFEST_API_VERSION
    from fleet_manager.planning import IDENTIFIER
    from fleet_manager.reconciler_journal import physical_resource_id

    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    long_machine = "node-" + "m" * 75  # 80 chars
    long_name_a = "svc-" + "a" * 100  # 104 chars
    long_name_b = "svc-" + "a" * 99 + "b"  # 104 chars, differs only at final char
    assert len(long_name_a) == 104
    assert len(long_name_b) == 104

    def _long_fleet_docs(services: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "apiVersion": MANIFEST_API_VERSION,
                "kind": "Fleet",
                "metadata": {"name": "canary-fleet"},
                "spec": {
                    "controller": long_machine,
                    "releaseLock": lock_v1["suite_release_sha256"],
                    "deploymentManager": {
                        "provider": "komodo",
                        "substrateRef": "komodo-core-1",
                    },
                },
            },
            {
                "apiVersion": MANIFEST_API_VERSION,
                "kind": "Machine",
                "metadata": {"name": long_machine},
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

    m_empty = compile_manifest_documents(_long_fleet_docs([]))
    m_v1 = compile_manifest_documents(
        _long_fleet_docs(
            [
                _service_doc(long_name_a, service_ref="services/chat", machine=long_machine),
                _service_doc(long_name_b, service_ref="services/index", machine=long_machine),
            ]
        )
    )
    m_v2 = compile_manifest_documents(
        _long_fleet_docs(
            [
                _service_doc(
                    long_name_a,
                    service_ref="services/chat",
                    machine=long_machine,
                    config={"logLevel": "debug"},
                ),
                _service_doc(long_name_b, service_ref="services/index", machine=long_machine),
            ]
        )
    )

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    state_path = tmp_path / "controller-state.json"
    _seed_admitted_state(state_path, m_empty)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )

    # 1. Deploy both 104-char deployments on the 80-char machine cleanly.
    rep1 = engine.reconcile(
        previous_manifest=m_empty,
        candidate_manifest=m_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep1.status == "converged"
    assert {o.service_name: o.status for o in rep1.outcomes} == {
        long_name_a: "converged",
        long_name_b: "converged",
    }

    # Verify EVERY derived ID is <= 128 chars, IDENTIFIER-valid, and collision-free across a & b!
    res_a = physical_resource_id(long_machine, long_name_a)
    res_b = physical_resource_id(long_machine, long_name_b)
    assert res_a != res_b
    for req in komodo.converge_requests:
        for val in (req.operation_id, req.resource, req.workload_id):
            assert len(val) <= 128
            assert IDENTIFIER.fullmatch(val)
    for spec in gw.candidate_routes.values():
        assert len(spec.staging_key) <= 128
        assert IDENTIFIER.fullmatch(spec.staging_key)
        assert len(spec.workload_id) <= 128
        assert IDENTIFIER.fullmatch(spec.workload_id)
    assert len({req.operation_id for req in komodo.converge_requests}) == 2
    assert len({spec.staging_key for spec in gw.candidate_routes.values()}) == 2

    # 2. Converge gen 2 update (verifies blue/green slot alternation still works on bounded IDs!).
    rep2 = engine.reconcile(
        candidate_manifest=m_v2,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep2.status == "converged"
    by_svc_2 = {o.service_name: o for o in rep2.outcomes}
    assert by_svc_2[long_name_a].status == "converged"
    assert by_svc_2[long_name_a].generation == 2
    wid_a = by_svc_2[long_name_a].workload_id
    assert wid_a is not None and wid_a.endswith("-slot-b")
    assert by_svc_2[long_name_b].status == "up_to_date"

    # 3. Delete both 104-char deployments -> bounded delete operation IDs pass NodeJournal fence!
    rep3 = engine.reconcile(
        candidate_manifest=m_empty,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep3.status == "converged"
    assert {o.service_name: o.status for o in rep3.outcomes} == {
        long_name_a: "stopped_and_unrouted",
        long_name_b: "stopped_and_unrouted",
    }
    journal = NodeJournal(
        tmp_path / f"{long_machine}.sqlite3",
        authority="fleet-controller",
        installation="controller",
        target=long_machine,
        existing_only=True,
    )
    for res in (res_a, res_b):
        rec = cast(Any, journal).inspect_named_external(resource=res)
        assert rec is not None
        rec_dict = rec.to_dict()
        assert rec_dict["status"] == "succeeded"
        assert len(rec_dict["operation"]) <= 128
        assert IDENTIFIER.fullmatch(rec_dict["operation"])


def test_invalid_override_readiness_probe_fails_preflight_with_zero_mutations(
    tmp_path: Path,
) -> None:
    from fleet_manager.reconciler_approvals import preflight_service
    from fleet_manager.suite_release import resolve_locked_release

    rel_v1, lock_v1, trusted, priv, _pub = _make_release("v2026.12.1", seed=1)
    override_digest = "sha256:" + "9" * 64
    override_image = f"ghcr.io/copilot-extensions/agent-chat-service@{override_digest}"

    m_initial = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    # Candidate BOTH deletes `index` AND overrides `chat` image -> preflight MUST reject invalid
    # override readiness probes BEFORE deleting `index` or staging any route for `chat`!
    m_override_and_delete = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    image=override_image,
                ),
            ],
        )
    )
    approval = sign_explicit_approval(
        previous_digest=str(m_initial["canonical_digest"]),
        candidate_digest=str(m_override_and_delete["canonical_digest"]),
        source_revision=REV_2,
        approved_items=[
            {
                "kind": "ServiceDeployment",
                "name": "chat",
                "action": "modified",
                "reasons": ["unapproved_image_override"],
            }
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )

    state_path = tmp_path / "controller-state.json"
    _seed_admitted_state(state_path, m_initial)
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    assert engine.reconcile(
        previous_manifest=m_initial,
        candidate_manifest=m_initial,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    ).status == "converged"

    converge_count_before = len(komodo.converge_requests)
    staged_before = dict(gw.candidate_routes)
    state_before = state_path.read_text(encoding="utf-8")
    events.clear()

    invalid_probes: list[dict[str, Any]] = [
        {"type": "exec", "command": []},
        {
            "type": "exec",
            "auth_required": False,
            "command": [],
            "interval_seconds": 10,
            "timeout_seconds": 3,
            "start_period_seconds": 5,
            "retries": 3,
        },
        {
            "type": "http",
            "auth_required": True,
            "scheme": "http",
            "port": 8080,
            "path": "/health",
            "interval_seconds": 10,
            "timeout_seconds": 3,
            "start_period_seconds": 5,
            "retries": 3,
        },
        {
            "type": "tcp",
            "auth_required": False,
            "interval_seconds": 10,
            "timeout_seconds": 3,
            "start_period_seconds": 5,
            "retries": 3,
        },
    ]

    for bad_probe in invalid_probes:
        raw_override_entry = {
            "image_digest": override_digest,
            "state_schema_version": 2,
            "compatible_from": 1,
            "service_ref": "services/chat",
            "readiness_probe": bad_probe,
        }
        with pytest.raises(PlanError):
            OverrideCompatibilityEvidence.from_dict(raw_override_entry, expected_digest=override_digest)

        with pytest.raises(PlanError):
            engine.reconcile(
                previous_manifest=m_initial,
                candidate_manifest=m_override_and_delete,
                suite_release=rel_v1,
                suite_release_lock=lock_v1,
                trusted_public_keys=trusted,
                source_revision=REV_2,
                explicit_approvals=approval,
                override_compatibility={override_digest: raw_override_entry},
            )

    # Zero mutations: no Gateway staging/unrouting, no Komodo converge/stop, no state changes!
    assert events == []
    assert gw.unrouted == []
    assert gw.candidate_routes == staged_before
    assert len(komodo.converge_requests) == converge_count_before
    assert komodo.stopped_services == []
    assert state_path.read_text(encoding="utf-8") == state_before
    persisted = ReconcileState.load(state_path)
    assert set(persisted.last_known_good) == {"chat", "index"}
    assert persisted.admitted_manifest_digest == m_initial["canonical_digest"]

    # Even if an OverrideCompatibilityEvidence's probe dict is mutated after construction,
    # preflight_service() still validates and rejects it before any effects!
    valid_probe: dict[str, Any] = {
        "type": "exec",
        "auth_required": False,
        "command": ["true"],
        "interval_seconds": 10,
        "timeout_seconds": 3,
        "start_period_seconds": 5,
        "retries": 3,
    }
    ev = OverrideCompatibilityEvidence(
        image_digest=override_digest,
        state_schema_version=2,
        compatible_from=1,
        service_ref="services/chat",
        readiness_probe=valid_probe,
    )
    assert ev.readiness_probe is not None
    ev.readiness_probe["command"] = []
    verified_rel = resolve_locked_release(
        rel_v1,
        lock_v1,
        trusted_public_keys=trusted,
        expected_release_lock=lock_v1["suite_release_sha256"],
    )
    with pytest.raises(PlanError, match="command"):
        preflight_service(
            "chat",
            m_override_and_delete["service_deployments"]["chat"],
            verified_release=verified_rel,
            override_compat={override_digest: ev},
        )


def test_reconcile_state_round_trips_12_level_admitted_manifest_boundary(
    tmp_path: Path,
) -> None:
    from fleet_manager.planning import canonical

    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)

    def _nested_config(levels: int) -> dict[str, Any]:
        node: Any = "leaf"
        for idx in range(levels, 0, -1):
            node = {f"l{idx}": node}
        return cast(dict[str, Any], node)

    # In a compiled manifest: root(0) -> service_deployments(1) -> chat(2) -> config(3).
    # Adding 9 nested keys puts "leaf" at depth 12 (exact input nesting limit!).
    m_depth_12 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    config=_nested_config(9),
                )
            ],
        )
    )
    # Confirm m_depth_12 sits at the EXACT 12-level canonical input boundary!
    canonical(m_depth_12)
    with pytest.raises(PlanError, match="nesting limit"):
        canonical({"wrapper": m_depth_12})

    m_depth_12_json = json.dumps(m_depth_12).encode("utf-8")

    # 1. Dry-run accepts the 12-level JSON manifest.
    dry_engine = ReconcileEngine()
    dry_rep = dry_engine.reconcile(
        previous_manifest=m_depth_12_json,
        candidate_manifest=m_depth_12_json,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
        dry_run=True,
    )
    assert dry_rep.status == "dry_run_ok"

    # 2. Live reconcile persists snapshot with embedded 12-level admitted_manifest & round-trips!
    state_path = tmp_path / "controller-state.json"
    _seed_admitted_state(state_path, m_depth_12)
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    live_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    live_rep = live_engine.reconcile(
        previous_manifest=m_depth_12_json,
        candidate_manifest=m_depth_12_json,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert live_rep.status == "converged"
    reloaded = ReconcileState.load(state_path)
    assert reloaded.admitted_manifest_digest == m_depth_12["canonical_digest"]
    assert reloaded.admitted_manifest == m_depth_12

    # 3. A compiled manifest at depth 15 (12-level config at depth 3) also round-trips cleanly.
    m_depth_15 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    config=_nested_config(12),
                )
            ],
        )
    )
    deep_state_path = tmp_path / "deep-state.json"
    ReconcileState(
        admitted_manifest_digest=str(m_depth_15["canonical_digest"]),
        admitted_manifest=m_depth_15,
    ).save(deep_state_path)
    reloaded_deep = ReconcileState.load(deep_state_path)
    assert reloaded_deep.admitted_manifest == m_depth_15

    # 4. A corrupt snapshot exceeding the snapshot depth bound (depth 17) is still rejected!
    too_deep: Any = "leaf"
    for idx in range(17):
        too_deep = {f"k{idx}": too_deep}
    bad_path = tmp_path / "too-deep-state.json"
    bad_path.write_text(json.dumps(too_deep), encoding="utf-8")
    with pytest.raises(PlanError):
        ReconcileState.load(bad_path)


def test_persistent_container_deltas_fail_closed_before_baseline_or_effects(
    tmp_path: Path,
) -> None:
    from fleet_manager.manifest_compiler import MANIFEST_API_VERSION

    def _container_doc(name: str, *, digest_char: str) -> dict[str, Any]:
        return {
            "apiVersion": MANIFEST_API_VERSION,
            "kind": "PersistentContainer",
            "metadata": {"name": name},
            "spec": {
                "placement": {"machine": "cde-1"},
                "image": f"ghcr.io/example-user/{name}@sha256:{digest_char * 64}",
                "policyClass": "unprivileged-approved",
                "privileged": False,
                "externalExposure": False,
                "volumes": [
                    {
                        "name": f"{name}-vol",
                        "mountPath": "/data",
                        "retentionPolicy": "preserve-on-delete",
                        "deleteOnRemove": False,
                    }
                ],
                "resources": {
                    "requests": {"cpuMillis": 500, "memoryMiB": 512, "diskGiB": 10},
                    "limits": {"cpuMillis": 1000, "memoryMiB": 1024, "diskGiB": 20},
                },
            },
        }

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    lock_sha1 = str(lock_v1["suite_release_sha256"])
    lock_sha2 = str(lock_v2["suite_release_sha256"])

    m_chat_only = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_sha1,
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_with_container_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_sha2,
            services=[_container_doc("worker-a", digest_char="a")],
        )
    )
    m_with_container_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_sha2,
            services=[_container_doc("worker-a", digest_char="b")],
        )
    )
    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_sha2, services=[])
    )

    # 1. Bootstrap with a PersistentContainer fails closed in both dry-run and live mode,
    #    with zero Gateway/Komodo effects and without persisting admitted_manifest_digest.
    bootstrap_state_path = tmp_path / "bootstrap-state.json"
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    bootstrap_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=bootstrap_state_path,
    )
    for dry_run in (True, False):
        with pytest.raises(PlanError, match="PersistentContainer reconciliation is not yet supported"):
            bootstrap_engine.reconcile(
                previous_manifest=None,
                candidate_manifest=m_with_container_v1,
                suite_release=rel_v2,
                suite_release_lock=lock_v2,
                trusted_public_keys=trusted,
                source_revision=REV_2,
                dry_run=dry_run,
            )
    assert events == []
    assert not bootstrap_state_path.exists()
    assert bootstrap_engine.state.admitted_manifest_digest is None

    # 2. Adding a PersistentContainer (even alongside removing `chat`) fails closed BEFORE
    #    recording admitted_manifest_digest or deleting `chat`!
    add_dir = tmp_path / "pc-add"
    add_dir.mkdir()
    add_state_path = add_dir / "add-state.json"
    ReconcileState(
        admitted_manifest_digest=str(m_chat_only["canonical_digest"]),
        admitted_manifest=m_chat_only,
        last_known_good={
            "chat": LastKnownGood(
                service_name="chat",
                machine="cde-1",
                generation=1,
                image=rel_v1["services"]["services/chat"]["image"],
                stack_id="stack-chat-gen-1-slot-a",
                workload_id="chat-gen-1-slot-a",
                serving_route_id="serving-chat-g1",
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
            )
        },
    ).save(add_state_path)
    add_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(add_dir),
        state_path=add_state_path,
    )
    for dry_run in (True, False):
        with pytest.raises(PlanError, match="PersistentContainer reconciliation is not yet supported"):
            add_engine.reconcile(
                previous_manifest=m_chat_only,
                candidate_manifest=m_with_container_v1,
                suite_release=rel_v2,
                suite_release_lock=lock_v2,
                trusted_public_keys=trusted,
                source_revision=REV_2,
                dry_run=dry_run,
            )
    assert events == []
    assert gw.unrouted == []
    assert komodo.stopped_services == []
    reloaded_add = ReconcileState.load(add_state_path)
    assert reloaded_add.admitted_manifest_digest == m_chat_only["canonical_digest"]
    assert "chat" in reloaded_add.last_known_good

    # 3. Updating a PersistentContainer fails closed with zero effects and unchanged baseline.
    upd_dir = tmp_path / "pc-upd"
    upd_dir.mkdir()
    upd_state_path = upd_dir / "update-state.json"
    _seed_admitted_state(upd_state_path, m_with_container_v1)
    upd_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(upd_dir),
        state_path=upd_state_path,
    )
    for dry_run in (True, False):
        with pytest.raises(PlanError, match="PersistentContainer reconciliation is not yet supported"):
            upd_engine.reconcile(
                previous_manifest=m_with_container_v1,
                candidate_manifest=m_with_container_v2,
                suite_release=rel_v2,
                suite_release_lock=lock_v2,
                trusted_public_keys=trusted,
                source_revision=REV_2,
                dry_run=dry_run,
            )
    assert events == []
    assert ReconcileState.load(upd_state_path).admitted_manifest_digest == (
        m_with_container_v1["canonical_digest"]
    )

    # 4. Removing a PersistentContainer fails closed with zero effects and unchanged baseline.
    for dry_run in (True, False):
        with pytest.raises(PlanError, match="PersistentContainer reconciliation is not yet supported"):
            upd_engine.reconcile(
                previous_manifest=m_with_container_v1,
                candidate_manifest=m_empty,
                suite_release=rel_v2,
                suite_release_lock=lock_v2,
                trusted_public_keys=trusted,
                source_revision=REV_2,
                dry_run=dry_run,
            )
    assert events == []
    assert ReconcileState.load(upd_state_path).admitted_manifest_digest == (
        m_with_container_v1["canonical_digest"]
    )


def test_large_config_journals_compact_digest_and_oversize_evidence_fails_preflight_before_mutations(
    tmp_path: Path,
) -> None:
    from fleet_manager.planning import canonical, digest
    from fleet_manager.reconciler_staging import MAX_EXTERNAL_EVIDENCE_BYTES
    from fleet_manager.reconciler_journal import (
        journal_read_evidence,
        physical_resource_id,
        read_external_owner_intent,
    )

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    m_empty = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )

    # Part A: A permitted 65,500-character config value passes preflight, converges cleanly,
    # forwards the full config to Komodo, and journals compact config_sha256 evidence well
    # below NodeJournal's 65,536-byte limit.
    large_config = {"payload": "a" * 65500}
    m_large_cfg = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc(
                    "chat",
                    service_ref="services/chat",
                    machine="cde-1",
                    config=large_config,
                )
            ],
        )
    )
    dir_a = tmp_path / "large_cfg"
    dir_a.mkdir()
    state_a = dir_a / "state.json"
    _seed_admitted_state(state_a, m_empty)
    events_a: list[str] = []
    gw_a = FakeGatewayAdapter(events_a)
    komodo_a = FakeKomodoAdapter(events_a, journal_dir=dir_a)
    engine_a = ReconcileEngine(
        gateway=gw_a,
        komodo=komodo_a,
        journal_factory=_journal_factory(dir_a),
        state_path=state_a,
    )
    rep_a = engine_a.reconcile(
        previous_manifest=m_empty,
        candidate_manifest=m_large_cfg,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_1,
    )
    assert rep_a.status == "converged"
    assert len(komodo_a.converge_requests) == 1
    assert komodo_a.converge_requests[0].config == large_config

    journal_a = _journal_factory(dir_a)("cde-1")
    owner_intent = read_external_owner_intent(
        journal_a, resource=physical_resource_id("cde-1", "chat")
    )
    evidence = journal_read_evidence(journal_a, owner_intent)["intended-effect"]
    assert "config" not in evidence
    assert evidence["config_sha256"] == digest(large_config)
    assert len(canonical(evidence)) < MAX_EXTERNAL_EVIDENCE_BYTES

    # Part B: A valid manifest whose complete projected NodeJournal evidence exceeds 65,536 bytes
    # (256 valid long secret bindings on a second desired service, alongside an earlier deletion
    # of `chat` and a valid sibling `dispatch`) MUST fail closed in preflight with ZERO mutations!
    oversize_secrets = {
        f"secret-{idx:03d}-{'k' * 90}": f"vault://fleet/svc/key-{idx:03d}/{'v' * 220}"
        for idx in range(256)
    }
    m_prev_chat = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_oversize = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("dispatch", service_ref="services/dispatch", machine="cde-1"),
                _service_doc(
                    "index",
                    service_ref="services/index",
                    machine="cde-1",
                    secrets=oversize_secrets,
                ),
            ],
        )
    )
    dir_b = tmp_path / "oversize_evidence"
    dir_b.mkdir()
    state_b = dir_b / "state.json"
    ReconcileState(
        admitted_manifest_digest=str(m_prev_chat["canonical_digest"]),
        admitted_manifest=m_prev_chat,
        last_known_good={
            "chat": LastKnownGood(
                service_name="chat",
                machine="cde-1",
                generation=1,
                image=rel_v1["services"]["services/chat"]["image"],
                stack_id="stack-chat-gen-1-slot-a",
                workload_id="chat-gen-1-slot-a",
                serving_route_id="serving-chat-g1",
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
            )
        },
    ).save(state_b)
    events_b: list[str] = []
    gw_b = FakeGatewayAdapter(events_b)
    komodo_b = FakeKomodoAdapter(events_b, journal_dir=dir_b)
    engine_b = ReconcileEngine(
        gateway=gw_b,
        komodo=komodo_b,
        journal_factory=_journal_factory(dir_b),
        state_path=state_b,
    )
    # Sign explicit approval for adding secret-bearing service + deleting chat so preflight runs.
    adm_preview = engine_b.reconcile(
        previous_manifest=m_prev_chat,
        candidate_manifest=m_oversize,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        dry_run=True,
    )
    if adm_preview.status == "blocked_admission":
        from fleet_manager.admission_policy import evaluate_admission

        dec = evaluate_admission(m_prev_chat, m_oversize, source_revision=REV_2)
        signed_approval = sign_explicit_approval(
            previous_digest=dec.previous_digest,
            candidate_digest=dec.candidate_digest,
            source_revision=REV_2,
            approved_items=[
                {
                    "kind": item.kind,
                    "name": item.name,
                    "action": item.action,
                    "reasons": list(item.reasons),
                }
                for item in dec.requires_explicit_approval
            ],
            approver_key_id=next(iter(trusted)),
            private_key_bytes=priv,
        )
    else:
        signed_approval = None

    for dry_run in (True, False):
        with pytest.raises(PlanError, match="NodeJournal limit"):
            engine_b.reconcile(
                previous_manifest=m_prev_chat,
                candidate_manifest=m_oversize,
                suite_release=rel_v1,
                suite_release_lock=lock_v1,
                trusted_public_keys=trusted,
                source_revision=REV_2,
                explicit_approvals=signed_approval,
                dry_run=dry_run,
            )
    assert events_b == []
    assert gw_b.candidate_routes == {}
    assert gw_b.unrouted == []
    assert gw_b.removed_candidates == []
    assert komodo_b.converge_requests == []
    assert komodo_b.stopped_services == []
    assert not (dir_b / "cde-1.sqlite3").exists()
    reloaded_b = ReconcileState.load(state_b)
    assert reloaded_b.admitted_manifest_digest == m_prev_chat["canonical_digest"]
    assert "chat" in reloaded_b.last_known_good
    assert pub_b64








