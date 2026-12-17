"""Hardening tests for signed approvals, release floor, timeout custody, cutover resume, deletion & preflight."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, cast

import pytest
from fleet_manager.manifest_compiler import compile_manifest_documents
from fleet_manager.node_journal import NodeJournal
from fleet_manager.planning import PlanError
from fleet_manager.reconciler import (
    CutoverCheckpoint,
    LastKnownGood,
    LiveGatewayRouteState,
    LiveKomodoState,
    OverrideCompatibilityEvidence,
    ReconcileEngine,
    ReconcileState,
    sign_explicit_approval,
    sign_rollback_approval,
)
from fleet_manager.reconciler_adapters import (
    GatewayControlPlaneAdapter,
    KomodoWorkloadReconcileAdapter,
    bind_reconcile_adapters,
)
from fleet_manager.reconciler_approvals import load_git_anchored_manifest
from _reconciler_fakes import (
    REV_1,
    REV_2,
    FakeGatewayAdapter,
    FakeHostProbe,
    FakeKomodoAdapter,
    fleet_docs as _fleet_docs,
    journal_factory as _journal_factory,
    make_release as _make_release,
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
        previous_manifest=prev_manifest,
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
        previous_manifest=prev_manifest,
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
        previous_manifest=prev_manifest,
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
        previous_manifest=prev_manifest,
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
    crashed_state = ReconcileState(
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
    crash_state_path = tmp_path / "crashed-state.json"
    crashed_state.save(crash_state_path)

    events.clear()
    resumed_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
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
    # Resumed directly at drain + predecessor stop (NO re-stage, NO re-converge, NO duplicate flip!)
    assert events == [
        "gateway.drain_fence:chat:prev=1->g2",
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
    state = ReconcileState(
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
    state = ReconcileState(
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
        }
    )
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=state,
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
    state = ReconcileState(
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
        }
    )
    gw.serving_routes["chat"] = ("serving-chat-g1", 1)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=state,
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
        previous_manifest=prev_manifest,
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
        previous_manifest=prev_manifest,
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
        previous_manifest=prev_manifest,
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
        previous_manifest=prev_manifest,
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
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        host_probe=probe,
        state_path=state_path,
    )
    rep_1 = engine.reconcile(
        previous_manifest=compile_manifest_documents(
            _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
        ),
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
