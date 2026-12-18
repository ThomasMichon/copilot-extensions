"""Tests for controller ReconcileEngine, crash recovery, candidate rollback, and CLI reconcile."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, cast

import pytest
from _reconciler_fakes import (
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
from fleet_manager.__main__ import main as cli_main
from fleet_manager.manifest_compiler import compile_manifest_documents
from fleet_manager.node_journal import NodeJournal
from fleet_manager.planning import PlanError
from fleet_manager.reconciler import (
    LastKnownGood,
    LiveKomodoState,
    ReadinessCheckResult,
    ReconcileEngine,
    sign_explicit_approval,
)


def test_canary_stateless_service_rollout_exact_ordering(tmp_path: Path) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release(
        "v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64
    )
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
        state=_admitted_state(prev_manifest),
        state_path=tmp_path / "controller-state.json",
    )

    report = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert report.status == "converged"
    assert report.admission_status == "admitted_standing"
    assert len(report.outcomes) == 1
    assert report.outcomes[0].status == "converged"
    assert report.outcomes[0].generation == 1
    assert report.outcomes[0].workload_id == "chat-gen-1-slot-a"
    assert komodo.saw_unknown_journal_before_converge["chat"] is True
    assert events == [
        "gateway.stage_candidate:chat:g1",
        "komodo.converge:chat:g1",
        "komodo.readiness:chat",
        "gateway.flip_serving:chat:g1",
        "gateway.drain_fence:chat:prev=None->g1",
    ]
    assert "chat" in engine.state.last_known_good
    assert engine.state.last_known_good["chat"].image == rel_v2["services"]["services/chat"]["image"]
    assert rel_v1["release_id"] == "v2026.12.1"


def test_fail_closed_before_any_gateway_or_komodo_call(tmp_path: Path) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel, lock, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock["suite_release_sha256"],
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
        state=_admitted_state(prev_manifest),
        state_path=tmp_path / "controller-state.json",
    )

    # 1. Tampered signature fails closed before any call
    tampered = copy.deepcopy(rel)
    tampered["published_at"] = 9999999999
    with pytest.raises(PlanError):
        engine.reconcile(
            previous_manifest=prev_manifest,
            candidate_manifest=cand_manifest,
            suite_release=tampered,
            suite_release_lock=lock,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert events == []

    # 2. Lock mismatch fails closed before any call
    bad_lock = copy.deepcopy(lock)
    bad_lock["services"]["services/chat"]["image_digest"] = "sha256:" + "e" * 64
    with pytest.raises(PlanError):
        engine.reconcile(
            previous_manifest=prev_manifest,
            candidate_manifest=cand_manifest,
            suite_release=rel,
            suite_release_lock=bad_lock,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert events == []

    # 3. Unapproved elevated admission delta (new external exposure + secret grant) fails closed
    elevated_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock["suite_release_sha256"],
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
    blocked = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=elevated_manifest,
        suite_release=rel,
        suite_release_lock=lock,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert blocked.status == "blocked_admission"
    assert "new_external_exposure" in (blocked.reason or "")
    assert "new_credential_grant" in (blocked.reason or "")
    assert events == []

    # 4. Unsigned approval JSON is REJECTED fail-closed!
    unsigned_approvals = {
        "schema": "fleet-manager.explicit-approvals",
        "version": 1,
        "previous_digest": prev_manifest["canonical_digest"],
        "candidate_digest": elevated_manifest["canonical_digest"],
        "source_revision": REV_2,
        "approved_items": [
            {
                "kind": "ServiceDeployment",
                "name": "chat",
                "action": "added",
                "reasons": ["new_credential_grant", "new_external_exposure"],
            }
        ],
    }
    with pytest.raises(PlanError):
        engine.reconcile(
            previous_manifest=prev_manifest,
            candidate_manifest=elevated_manifest,
            suite_release=rel,
            suite_release_lock=lock,
            trusted_public_keys=trusted,
            source_revision=REV_2,
            explicit_approvals=unsigned_approvals,
        )
    assert events == []

    # 5. Ed25519-signed approval bound to BOTH previous_digest and candidate_digest unblocks cleanly
    approvals = sign_explicit_approval(
        previous_digest=str(prev_manifest["canonical_digest"]),
        candidate_digest=str(elevated_manifest["canonical_digest"]),
        source_revision=REV_2,
        approved_items=[
            {
                "kind": "ServiceDeployment",
                "name": "chat",
                "action": "added",
                "reasons": ["new_credential_grant", "new_external_exposure"],
            }
        ],
        approver_key_id="suite-key",
        private_key_bytes=priv,
    )
    admitted = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=elevated_manifest,
        suite_release=rel,
        suite_release_lock=lock,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        explicit_approvals=approvals,
    )
    assert admitted.status == "converged"
    assert admitted.admission_status == "admitted_explicit"
    assert rel_v1["release_id"] == "v2026.12.1"


def test_komodo_timeout_leaves_unknown_and_recovers_via_live_readback_before_retry(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel, lock, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    komodo.timeout_services.add("chat")

    # Pass 1: Komodo times out -> retains UNKNOWN in NodeJournal, candidate route, AND checkpoint.
    state_path = tmp_path / "controller-state.json"
    _seed_admitted_state(state_path, prev_manifest)
    engine_1 = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    report_1 = engine_1.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel,
        suite_release_lock=lock,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert report_1.status == "partial_failure"
    assert report_1.outcomes[0].status == "komodo_timeout"
    assert len(gw.removed_candidates) == 0
    assert "chat" in engine_1.state.active_cutovers
    assert "chat" not in gw.serving_routes

    journal = NodeJournal(
        tmp_path / "cde-1.sqlite3",
        authority="fleet-controller",
        installation="controller",
        target="cde-1",
        existing_only=True,
    )
    unsettled = cast(Any, journal).inspect_named_external(resource="cde-1.chat-stack")
    assert unsettled is not None
    assert unsettled.to_dict()["status"] == "unknown"

    # Pass 2: Fresh ReconcileEngine inspects live Komodo state (definitively absent), settles failed,
    # removes the retained stale candidate route, and advances cleanly to gen 2.
    events.clear()
    engine_2 = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state_path=state_path,
    )
    report_2 = engine_2.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel,
        suite_release_lock=lock,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert report_2.status == "converged"
    assert report_2.outcomes[0].recovered_from_unknown is True
    assert report_2.outcomes[0].generation == 2
    assert len(gw.removed_candidates) == 1
    assert events[0] == "komodo.inspect:chat"
    assert events[1].startswith("gateway.remove_candidate:chat:")
    assert events[2] == "gateway.stage_candidate:chat:g2"
    assert events[3] == "komodo.converge:chat:g2"
    assert rel_v1["release_id"] == "v2026.12.1"


def test_failed_candidate_readiness_tears_down_candidate_and_preserves_siblings(
    tmp_path: Path,
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release(
        "v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64
    )
    prev_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("dispatch", service_ref="services/dispatch", machine="cde-1"),
            ],
        )
    )
    cand_manifest = compile_manifest_documents(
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
        }
    )
    gw.serving_routes["chat"] = ("serving-chat-g1", 1)
    komodo.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=False,
        state_compatible=True,
        observed_state_schema=1,
        reason="healthcheck-503",
    )

    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=state,
        state_path=tmp_path / "controller-state.json",
    )
    report = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert report.status == "partial_failure"
    by_service = {o.service_name: o for o in report.outcomes}
    assert by_service["chat"].status == "rolled_back_candidate"
    assert by_service["chat"].reason == "healthcheck-503"
    assert by_service["chat"].workload_id == "chat-gen-2-slot-b"
    assert by_service["dispatch"].status == "converged"
    # Failed candidate workload chat-gen-2-slot-b was torn down; serving chat-gen-1-slot-a untouched!
    assert ("chat", "cde-1", "chat-gen-2-slot-b", True) in komodo.stopped_services
    assert all(wid != "chat-gen-1-slot-a" for _, _, wid, _ in komodo.stopped_services)
    assert gw.serving_routes["chat"] == ("serving-chat-g1", 1)
    assert state.last_known_good["chat"].image == rel_v1["services"]["services/chat"]["image"]
    assert state.last_known_good["dispatch"].image == rel_v2["services"]["services/dispatch"]["image"]
    assert any(svc == "chat" for svc, _rid in gw.removed_candidates)


def test_unreachable_host_is_unknown_and_deletion_preserves_volumes(tmp_path: Path) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel, lock, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-2"),
            ],
        )
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock["suite_release_sha256"], services=[])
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
                image=rel["services"]["services/chat"]["image"],
                stack_id="stack-chat-gen-1-slot-a",
                workload_id="chat-gen-1-slot-a",
                serving_route_id="serving-chat-g1",
                slot="chat-slot",
                path_prefix="/chat",
                state_schema_version=1,
            ),
            "index": LastKnownGood(
                service_name="index",
                machine="cde-2",
                generation=1,
                image=rel["services"]["services/index"]["image"],
                stack_id="stack-index-gen-1-slot-a",
                workload_id="index-gen-1-slot-a",
                serving_route_id="serving-index-g1",
                slot="index-slot",
                path_prefix="/index",
                state_schema_version=1,
            ),
        }
    )
    gw.serving_routes["chat"] = ("serving-chat-g1", 1)
    gw.serving_routes["index"] = ("serving-index-g1", 1)

    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        host_probe=FakeHostProbe(unreachable={"cde-2"}),
        state=state,
        state_path=tmp_path / "controller-state.json",
    )
    report = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel,
        suite_release_lock=lock,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert report.host_states == {"cde-1": "reachable", "cde-2": "unknown"}
    by_service = {o.service_name: o for o in report.outcomes}

    assert by_service["chat"].status == "stopped_and_unrouted"
    assert by_service["chat"].volumes_preserved is True
    assert by_service["chat"].volumes_deleted is False
    assert gw.unrouted == ["chat", "index"]
    assert komodo.stopped_services == [("chat", "cde-1", "chat-gen-1-slot-a", True)]

    assert by_service["index"].status == "unknown"
    assert by_service["index"].volumes_preserved is True
    assert by_service["index"].volumes_deleted is False
    assert "index" not in gw.serving_routes
    assert "index" in state.last_known_good
    assert rel_v1["release_id"] == "v2026.12.1"


def test_cli_reconcile_dry_run_live_guard_and_required_manifest_revision(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel, lock, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    prev_path = tmp_path / "prev.json"
    cand_path = tmp_path / "cand.json"
    rel_path = tmp_path / "suite-release.json"
    lock_path = tmp_path / "suite-release.lock.json"
    pub_path = tmp_path / "pubkey.json"
    prev_path.write_text(json.dumps(prev_manifest), encoding="utf-8")
    cand_path.write_text(json.dumps(cand_manifest), encoding="utf-8")
    rel_path.write_text(json.dumps(rel), encoding="utf-8")
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    pub_path.write_text(json.dumps({"keys": trusted}), encoding="utf-8")

    # 1. --dry-run succeeds cleanly with zero mutations
    rc = cli_main(
        [
            "reconcile",
            "--manifest",
            str(cand_path),
            "--previous",
            str(prev_path),
            "--release",
            str(rel_path),
            "--lock",
            str(lock_path),
            "--pubkey",
            str(pub_path),
            "--manifest-revision",
            REV_2,
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "dry_run_ok"
    assert payload["outcomes"][0]["service_name"] == "chat"
    assert payload["outcomes"][0]["status"] == "planned"

    # 2. Live execution without explicitly wired adapters fails closed immediately (exit 1)!
    rc_live = cli_main(
        [
            "reconcile",
            "--manifest",
            str(cand_path),
            "--previous",
            str(prev_path),
            "--release",
            str(rel_path),
            "--lock",
            str(lock_path),
            "--pubkey",
            str(pub_path),
            "--manifest-revision",
            REV_2,
            "--json",
        ]
    )
    assert rc_live == 1
    assert "GatewayControlPlaneAdapter" in capsys.readouterr().err

    # 3. Missing --manifest-revision fails closed (NEVER substitutes release git_commit)!
    rc_no_rev = cli_main(
        [
            "reconcile",
            "--manifest",
            str(cand_path),
            "--previous",
            str(prev_path),
            "--release",
            str(rel_path),
            "--lock",
            str(lock_path),
            "--pubkey",
            str(pub_path),
            "--dry-run",
            "--json",
        ]
    )
    assert rc_no_rev == 1
    assert "never substitute" in capsys.readouterr().err

    # 4. Without --previous, adding Fleet + Machines requires explicit approval -> exit 2
    rc_blocked = cli_main(
        [
            "reconcile",
            "--manifest",
            str(cand_path),
            "--release",
            str(rel_path),
            "--lock",
            str(lock_path),
            "--pubkey",
            str(pub_path),
            "--manifest-revision",
            REV_2,
            "--dry-run",
            "--json",
        ]
    )
    assert rc_blocked == 2
    blocked_payload = json.loads(capsys.readouterr().out)
    assert blocked_payload["status"] == "blocked_admission"

    # 5. Tampered release fails closed with exit code 1
    tampered_rel = copy.deepcopy(rel)
    tampered_rel["published_at"] = 9999999999
    tampered_path = tmp_path / "tampered-release.json"
    tampered_path.write_text(json.dumps(tampered_rel), encoding="utf-8")
    rc_tampered = cli_main(
        [
            "reconcile",
            "--manifest",
            str(cand_path),
            "--previous",
            str(prev_path),
            "--release",
            str(tampered_path),
            "--lock",
            str(lock_path),
            "--pubkey",
            str(pub_path),
            "--manifest-revision",
            REV_2,
            "--dry-run",
            "--json",
        ]
    )
    assert rc_tampered == 1
    assert rel_v1["release_id"] == "v2026.12.1"


def test_state_schema_incompatibility_and_recovery_in_progress_fail_closed(tmp_path: Path) -> None:
    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel, lock, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    komodo.readiness_overrides["chat"] = ReadinessCheckResult(
        ready=True,
        state_compatible=False,
        observed_state_schema=99,
        reason="state-schema-99-incompatible",
    )
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=_admitted_state(prev_manifest),
        state_path=tmp_path / "controller-state.json",
    )

    with pytest.raises(PlanError, match="dirty"):
        engine.reconcile(
            previous_manifest=prev_manifest,
            candidate_manifest=cand_manifest,
            suite_release=rel,
            suite_release_lock=lock,
            trusted_public_keys=trusted,
            source_revision=REV_2,
            source_dirty=True,
        )
    assert events == []

    report = engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel,
        suite_release_lock=lock,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert report.status == "partial_failure"
    assert report.outcomes[0].status == "rolled_back_candidate"
    assert report.outcomes[0].reason == "state-schema-99-incompatible"
    assert "chat" not in gw.serving_routes

    komodo.readiness_overrides.clear()
    komodo.timeout_services.add("chat")
    timeout_report = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel,
        suite_release_lock=lock,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert timeout_report.outcomes[0].status == "komodo_timeout"

    komodo.live_state["chat-gen-2-slot-b"] = LiveKomodoState(
        exists=True,
        stack_id="stack-chat-gen-2-slot-b",
        workload_id="chat-gen-2-slot-b",
        generation=2,
        in_progress=True,
    )
    events.clear()
    pending_report = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel,
        suite_release_lock=lock,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert pending_report.outcomes[0].status == "recovery_pending"
    assert events == ["komodo.inspect:chat"]
    assert rel_v1["release_id"] == "v2026.12.1"


def test_reconciler_257th_pending_retirement_persists_and_full_backlog_blocks_before_flip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """257th deferred predecessor retirement persists cleanly; true capacity blocks before route flip."""
    from fleet_manager import reconciler_models
    from fleet_manager.reconciler_models import (
        KomodoConvergeError,
        PendingRetirement,
        ReconcileState,
    )

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    rel_v3, lock_v3, _, _, _ = _make_release("v2026.12.3", seed=3, priv_key=priv, pub_b64=pub_b64)
    empty_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    prev_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    cand_v3 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v3["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )

    state_path = tmp_path / "reconcile-state.json"
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=_admitted_state(empty_manifest),
        state_path=state_path,
    )
    init_report = engine.reconcile(
        candidate_manifest=prev_manifest,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert init_report.status == "converged"

    # Seed 256 outstanding predecessor retirements on an unreachable machine so none drain.
    engine.state.pending_retirements = [
        PendingRetirement(
            service_name="legacy",
            machine="offline-node",
            workload_id=f"legacy-gen-{i}-slot-a",
            stack_id=f"stack-legacy-{i}",
            generation=i,
        )
        for i in range(1, 257)
    ]
    engine.state.save(state_path)
    assert len(ReconcileState.load(state_path).pending_retirements) == 256

    # Fail predecessor stop for chat during upgrade -> appends the 257th pending retirement.
    pred_chat_wid = engine.state.last_known_good["chat"].workload_id
    orig_stop = komodo.stop_service

    def _fail_pred_chat_stop(
        service_name: str, *, workload_id: str | None = None, **kwargs: Any
    ) -> None:
        if service_name == "legacy" or (service_name == "chat" and workload_id == pred_chat_wid):
            raise KomodoConvergeError("simulated predecessor stop failure")
        orig_stop(service_name, workload_id=workload_id, **kwargs)

    monkeypatch.setattr(komodo, "stop_service", _fail_pred_chat_stop)

    report_257 = engine.reconcile(
        candidate_manifest=cand_manifest,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert report_257.status == "converged"
    assert {o.service_name: o.status for o in report_257.outcomes} == {
        "chat": "converged",
        "index": "converged",
    }
    reloaded = ReconcileState.load(state_path)
    assert len(reloaded.pending_retirements) == 257
    assert any(
        item.service_name == "chat" and item.workload_id == pred_chat_wid
        for item in reloaded.pending_retirements
    )

    # When the durable backlog is genuinely at capacity, promotion is blocked BEFORE flipping
    # the serving route, no pending retirement is discarded, and sibling services still reconcile.
    serving_chat_before = gw.serving_routes["chat"]
    monkeypatch.setattr(reconciler_models, "MAX_PENDING_RETIREMENTS", 257)
    # Remove index's predecessor so index does not require backlog capacity (proving sibling isolation).
    engine.state.last_known_good.pop("index")
    engine.state.save(state_path)

    full_report = engine.reconcile(
        candidate_manifest=cand_v3,
        suite_release=rel_v3,
        suite_release_lock=lock_v3,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    outcomes_by_svc = {o.service_name: o for o in full_report.outcomes}
    assert outcomes_by_svc["chat"].status == "recovery_pending"
    assert outcomes_by_svc["chat"].reason == "pending-retirement-backlog-full"
    assert gw.serving_routes["chat"] == serving_chat_before
    assert outcomes_by_svc["index"].status == "converged"
    assert len(ReconcileState.load(state_path).pending_retirements) == 257


def test_reconciler_reloads_authoritative_state_under_lease_when_state_and_state_path_both_supplied(
    tmp_path: Path,
) -> None:
    """Two engines initialized with state + state_path before either runs must reload durable state under lease."""
    from fleet_manager.reconciler_models import ReconcileState

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    empty_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    manifest_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    manifest_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    state_path = tmp_path / "shared-state.json"
    events_1: list[str] = []
    events_2: list[str] = []
    gw_1, komodo_1 = FakeGatewayAdapter(events_1), FakeKomodoAdapter(events_1, journal_dir=tmp_path)
    gw_2, komodo_2 = FakeGatewayAdapter(events_2), FakeKomodoAdapter(events_2, journal_dir=tmp_path)
    jf = _journal_factory(tmp_path)

    # Both engines are constructed with both state and state_path BEFORE either runs.
    engine_1 = ReconcileEngine(
        gateway=gw_1, komodo=komodo_1, journal_factory=jf,
        state=_admitted_state(empty_manifest), state_path=state_path,
    )
    engine_2 = ReconcileEngine(
        gateway=gw_2, komodo=komodo_2, journal_factory=jf,
        state=_admitted_state(empty_manifest), state_path=state_path,
    )

    rep_v2 = engine_1.reconcile(
        candidate_manifest=manifest_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    assert rep_v2.status == "converged"
    assert ReconcileState.load(state_path).release_floor is not None
    assert ReconcileState.load(state_path).release_floor.release_id == "v2026.12.2"  # type: ignore[union-attr]

    # Engine 2 still holds the pre-R2 in-memory snapshot; under the lease it must reload R2
    # from state_path and reject R1 without rollback approval, performing zero side effects.
    with pytest.raises(PlanError, match="rollback|floor"):
        engine_2.reconcile(
            candidate_manifest=manifest_v1,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert events_2 == []
    persisted = ReconcileState.load(state_path)
    assert persisted.release_floor is not None
    assert persisted.release_floor.release_id == "v2026.12.2"
    assert persisted.last_known_good["chat"].suite_release_sha256 == lock_v2["suite_release_sha256"]


def test_reconciler_257th_observed_service_persists_and_full_observed_capacity_blocks_before_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retained deletions > 256 LKG entries persist cleanly; true capacity blocks before effects."""
    from fleet_manager import reconciler_models
    from fleet_manager.reconciler_models import ReconcileState

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    empty_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    cand_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[
                _service_doc("chat", service_ref="services/chat", machine="cde-1"),
                _service_doc("index", service_ref="services/index", machine="cde-1"),
            ],
        )
    )
    state_path = tmp_path / "observed-state.json"
    seeded = _admitted_state(empty_manifest)
    # Seed 256 retained LKG entries on an unreachable host (simulating retained failed deletions).
    for i in range(1, 257):
        seeded.last_known_good[f"retained-{i}"] = LastKnownGood(
            service_name=f"retained-{i}",
            machine="offline-node",
            generation=1,
            image=f"ghcr.io/example/retained-{i}@sha256:{'a' * 64}",
            stack_id=f"stack-retained-{i}",
            serving_route_id=f"serving-retained-{i}-g1",
            slot=f"retained-{i}",
            path_prefix=f"/retained-{i}",
            state_schema_version=1,
            workload_id=f"retained-{i}-gen-1-slot-a",
            deployment_digest="b" * 64,
            suite_release_sha256=lock_v1["suite_release_sha256"],
            converge_digest="c" * 64,
        )
    seeded.save(state_path)
    assert len(ReconcileState.load(state_path).last_known_good) == 256

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    host_probe = FakeHostProbe(unreachable={"offline-node"})
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        host_probe=host_probe,
        state_path=state_path,
    )

    # Reconciling a 257th service ("chat") persists cleanly without hitting 256-item canonical cap.
    rep_257 = engine.reconcile(
        candidate_manifest=cand_v1,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    outcomes_257 = {o.service_name: o for o in rep_257.outcomes}
    assert outcomes_257["chat"].status == "converged"
    reloaded = ReconcileState.load(state_path)
    assert len(reloaded.last_known_good) == 257
    assert "chat" in reloaded.last_known_good

    # At true MAX_OBSERVED_SERVICES capacity, introducing a new service ("index") is refused
    # BEFORE any Gateway/Komodo mutations, while existing "chat" still upgrades cleanly.
    events.clear()
    monkeypatch.setattr(reconciler_models, "MAX_OBSERVED_SERVICES", 257)
    rep_full = engine.reconcile(
        candidate_manifest=cand_v2,
        suite_release=rel_v2,
        suite_release_lock=lock_v2,
        trusted_public_keys=trusted,
        source_revision=REV_2,
    )
    outcomes_full = {o.service_name: o for o in rep_full.outcomes}
    assert outcomes_full["chat"].status == "converged"
    assert outcomes_full["index"].status == "recovery_pending"
    assert outcomes_full["index"].reason == "observed-state-capacity-full"
    assert not any("index" in ev for ev in events if not ev.startswith("komodo.inspect:"))
    assert "index" not in gw.serving_routes
    assert len(ReconcileState.load(state_path).last_known_good) == 257


def test_reconcile_deletion_bounds_long_id_delete_effect_under_65536_bytes_across_passes(
    tmp_path: Path,
) -> None:
    """Deleting 250+ long-ID workloads pre-sizes each NodeJournal delete effect <= 65,536 bytes."""
    from fleet_manager.reconciler_models import PendingRetirement, ReconcileState

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    empty_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    with_chat = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    delete_chat = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v2["suite_release_sha256"], services=[])
    )

    state_path = tmp_path / "delete-long-ids.json"
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=_admitted_state(empty_manifest),
        state_path=state_path,
    )
    assert (
        engine.reconcile(
            candidate_manifest=with_chat,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        ).status
        == "converged"
    )

    # Seed 250 pending retirements with 120+ char workload/stack IDs (~75 KB if put in one intent).
    prefix = "chat-" + ("x" * 100)
    engine.state.pending_retirements = [
        PendingRetirement(
            service_name="chat",
            machine="cde-1",
            workload_id=f"{prefix}-w-{i:04d}",
            stack_id=f"{prefix}-s-{i:04d}",
            generation=i + 10,
        )
        for i in range(250)
    ]
    engine.state.save(state_path)

    # Pass 1: deletes only the largest prefix fitting <= 65,536 bytes and retains excess targets.
    # Prevent process_pending_retirements from draining them before reconcile_deletion by invoking
    # reconcile_deletion directly with the loaded state.
    from fleet_manager.reconciler_deletion import reconcile_deletion

    st = ReconcileState.load(state_path)
    jf = _journal_factory(tmp_path)
    out1 = reconcile_deletion(
        "chat",
        state=st,
        prev_service=None,
        host_states={"cde-1": "reachable"},
        dry_run=False,
        authority="fleet-controller",
        principal="reconciler",
        account="fleet",
        gateway=gw,
        komodo=komodo,
        journal_factory=jf,
        persist_state=lambda: st.save(state_path),
    )
    assert out1.status == "recovery_pending"
    assert out1.reason == "delete-retirement-batch-remaining"
    after_1 = ReconcileState.load(state_path)
    assert 0 < len(after_1.pending_retirements) < 250

    # Subsequent passes drain remaining targets cleanly without ever exceeding 65,536 bytes.
    from functools import partial

    final_out = out1
    for _ in range(5):
        if final_out.status == "stopped_and_unrouted":
            break
        st = ReconcileState.load(state_path)
        final_out = reconcile_deletion(
            "chat",
            state=st,
            prev_service=None,
            host_states={"cde-1": "reachable"},
            dry_run=False,
            authority="fleet-controller",
            principal="reconciler",
            account="fleet",
            gateway=gw,
            komodo=komodo,
            journal_factory=jf,
            persist_state=partial(st.save, state_path),
        )
    assert final_out.status == "stopped_and_unrouted"
    final_state = ReconcileState.load(state_path)
    assert final_state.pending_retirements == []
    assert "chat" not in final_state.last_known_good
    assert delete_chat["service_deployments"] == {}


def test_reconcile_report_as_dict_renders_above_513_last_known_good_entries() -> None:
    """ReconcileReport.as_dict() serializes >513 retained LKG entries consistent with state bounds."""
    from fleet_manager.reconciler_models import ReconcileReport, ServiceReconcileOutcome

    lkg_entries = {
        f"svc-{i:04d}": {
            "service_name": f"svc-{i:04d}",
            "machine": f"offline-node-{i:04d}",
            "generation": 1,
            "image": f"ghcr.io/example/svc-{i:04d}@sha256:{'a' * 64}",
            "stack_id": f"stack-svc-{i:04d}",
            "workload_id": f"svc-{i:04d}-gen-1-slot-a",
            "serving_route_id": f"serving-svc-{i:04d}-g1",
            "slot": f"svc-{i:04d}",
            "path_prefix": f"/svc-{i:04d}",
            "state_schema_version": 1,
            "deployment_digest": "b" * 64,
            "suite_release_sha256": "c" * 64,
            "converge_digest": "d" * 64,
            "external_exposure": None,
        }
        for i in range(520)
    }
    host_states = {"cde-1": "reachable", **{f"offline-node-{i:04d}": "unreachable" for i in range(520)}}
    report = ReconcileReport(
        status="converged",
        fleet_name="test-fleet",
        release_id="v2026.12.1",
        release_sha256="c" * 64,
        release_floor_sha256="c" * 64,
        source_revision=REV_2,
        candidate_digest="e" * 64,
        dry_run=False,
        admission_status="admitted",
        host_states=host_states,
        outcomes=(
            ServiceReconcileOutcome(
                service_name="chat",
                machine="cde-1",
                action="converge",
                status="converged",
                generation=1,
            ),
        ),
        last_known_good=lkg_entries,
    )
    rendered = report.as_dict()
    assert len(rendered["last_known_good"]) == 520
    assert len(rendered["host_states"]) == 521
    assert len(rendered["canonical_digest"]) == 64


def test_reconciler_bounded_drain_timeout_budget_forces_exact_target_cutoff_across_restarts(
    tmp_path: Path,
) -> None:
    """Repeated drain timeouts across controller restarts expire budget and apply exact-target cutoff."""
    from fleet_manager.reconciler_models import KomodoTimeoutError, ReconcileState

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    rel_v3, lock_v3, _, _, _ = _make_release("v2026.12.3", seed=3, priv_key=priv, pub_b64=pub_b64)
    empty_m = compile_manifest_documents(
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

    class _AlwaysDrainTimeoutGateway(FakeGatewayAdapter):
        def __init__(self, ev: list[str]) -> None:
            super().__init__(ev)
            self.fail_drain = False

        def drain_and_fence_predecessor(
            self, service_name: str, *, predecessor_generation: int | None, active_generation: int
        ) -> None:
            if self.fail_drain and service_name == "chat":
                raise KomodoTimeoutError("persistent predecessor drain timeout")
            super().drain_and_fence_predecessor(
                service_name,
                predecessor_generation=predecessor_generation,
                active_generation=active_generation,
            )

    state_path = tmp_path / "drain-budget.json"
    gw = _AlwaysDrainTimeoutGateway(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    jf = _journal_factory(tmp_path)

    # Seed R1 on disk.
    ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf,
        state=_admitted_state(empty_m), state_path=state_path,
    ).reconcile(
        candidate_manifest=m_v1, suite_release=rel_v1, suite_release_lock=lock_v1,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    pred_wid = ReconcileState.load(state_path).last_known_good["chat"].workload_id

    # Enable persistent drain timeout and restart a fresh ReconcileEngine on every pass.
    gw.fail_drain = True
    rep1 = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_v2, suite_release=rel_v2, suite_release_lock=lock_v2,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert rep1.outcomes[0].status == "recovery_pending"
    assert rep1.outcomes[0].reason == "predecessor-drain-timeout-checkpoint-retained"
    assert ReconcileState.load(state_path).active_cutovers["chat"].drain_timeout_attempts == 1

    rep2 = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_v2, suite_release=rel_v2, suite_release_lock=lock_v2,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert rep2.outcomes[0].status == "recovery_pending"
    assert rep2.outcomes[0].reason == "predecessor-drain-timeout-checkpoint-retained"
    assert ReconcileState.load(state_path).active_cutovers["chat"].drain_timeout_attempts == 2

    # Pass 3 (fresh restarted controller): handoff budget (3) expires -> exact-target cutoff stops
    # ONLY pred_wid, commits gen 2 LKG, and clears active_cutovers so later updates are unblocked!
    rep3 = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_v2, suite_release=rel_v2, suite_release_lock=lock_v2,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert rep3.status == "converged"
    assert rep3.outcomes[0].status == "converged"
    assert rep3.outcomes[0].reason == "predecessor-drain-budget-expired-forced-cutoff"
    saved3 = ReconcileState.load(state_path)
    assert "chat" not in saved3.active_cutovers
    assert saved3.last_known_good["chat"].generation == 2
    stopped_wids = [wid for _, _, wid, _ in komodo.stopped_services]
    assert pred_wid in stopped_wids
    assert saved3.last_known_good["chat"].workload_id not in stopped_wids

    # Pass 4: Later desired update (R3) is no longer permanently wedged.
    gw.fail_drain = False
    rep4 = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_v3, suite_release=rel_v3, suite_release_lock=lock_v3,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert rep4.status == "converged"
    assert ReconcileState.load(state_path).last_known_good["chat"].generation == 3


def test_preflight_rejects_signed_release_with_incompatible_protocol_range_before_mutation(
    tmp_path: Path,
) -> None:
    """Signed release with non-overlapping API range or unsupported conduit version fails preflight."""
    from fleet_manager.suite_release import (
        build_suite_release_lock,
        sign_suite_release,
        verify_suite_release,
    )

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    empty_m = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    # Build a validly signed release whose chat service requires API [2, 3] (non-overlapping with [1, 1]).
    unsigned = {k: v for k, v in copy.deepcopy(rel_v1).items() if k != "signature"}
    unsigned["release_id"] = "v2026.12.9"
    unsigned["services"]["services/chat"]["protocol_versions"]["api"] = {"min": 2, "max": 3}
    key_id = next(iter(trusted))
    bad_rel = sign_suite_release(unsigned, key_id=key_id, private_key_bytes=priv)
    bad_lock = build_suite_release_lock(verify_suite_release(bad_rel, trusted_public_keys=trusted))
    cand_bad = compile_manifest_documents(
        _fleet_docs(
            release_lock=bad_lock["suite_release_sha256"],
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
        state=_admitted_state(empty_m),
        state_path=tmp_path / "controller-state.json",
    )
    with pytest.raises(PlanError, match="API range"):
        engine.reconcile(
            candidate_manifest=cand_bad,
            suite_release=bad_rel,
            suite_release_lock=bad_lock,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert events == []


def test_cross_machine_drain_timeout_with_unreachable_predecessor_commits_forward_and_defers_retirement(
    tmp_path: Path,
) -> None:
    """Cross-machine move with drain timeouts + unreachable predecessor commits forward after budget."""
    from fleet_manager.reconciler_models import KomodoTimeoutError, ReconcileState

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    rel_v3, lock_v3, _, _, _ = _make_release("v2026.12.3", seed=3, priv_key=priv, pub_b64=pub_b64)
    empty_m = compile_manifest_documents(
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
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-2")],
        )
    )
    m_v3 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v3["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-2")],
        )
    )

    events: list[str] = []

    class _DrainTimeoutGw(FakeGatewayAdapter):
        def __init__(self, ev: list[str]) -> None:
            super().__init__(ev)
            self.fail_drain = False

        def drain_and_fence_predecessor(
            self, service_name: str, *, predecessor_generation: int | None, active_generation: int
        ) -> None:
            if self.fail_drain and service_name == "chat":
                raise KomodoTimeoutError("drain timeout")
            super().drain_and_fence_predecessor(
                service_name,
                predecessor_generation=predecessor_generation,
                active_generation=active_generation,
            )

    state_path = tmp_path / "cross-machine-drain.json"
    gw = _DrainTimeoutGw(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    jf = _journal_factory(tmp_path)

    # Initial deploy on cde-1.
    ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf,
        state=_admitted_state(empty_m), state_path=state_path,
    ).reconcile(
        candidate_manifest=m_v1, suite_release=rel_v1, suite_release_lock=lock_v1,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    pred_wid = ReconcileState.load(state_path).last_known_good["chat"].workload_id

    # Move chat to cde-2 while cde-1 is unreachable AND Gateway drain times out.
    gw.fail_drain = True
    probe = FakeHostProbe(unreachable={"cde-1"})
    for expected_attempts in (1, 2):
        rep = ReconcileEngine(
            gateway=gw, komodo=komodo, journal_factory=jf,
            host_probe=probe, state_path=state_path,
        ).reconcile(
            candidate_manifest=m_v2, suite_release=rel_v2, suite_release_lock=lock_v2,
            trusted_public_keys=trusted, source_revision=REV_2,
        )
        assert rep.outcomes[0].status == "recovery_pending"
        assert ReconcileState.load(state_path).active_cutovers["chat"].drain_timeout_attempts == expected_attempts

    # 3rd pass: budget expired on cross-machine move -> commits forward on cde-2 and retains
    # exact cde-1 predecessor in pending_retirements!
    rep3 = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf,
        host_probe=probe, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_v2, suite_release=rel_v2, suite_release_lock=lock_v2,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert rep3.status == "converged"
    assert rep3.outcomes[0].reason == "predecessor-drain-budget-expired-forced-cutoff"
    saved3 = ReconcileState.load(state_path)
    assert "chat" not in saved3.active_cutovers
    assert saved3.last_known_good["chat"].machine == "cde-2"
    assert any(
        item.machine == "cde-1" and item.workload_id == pred_wid
        for item in saved3.pending_retirements
    )

    # Later desired update (R3 on cde-2) proceeds cleanly.
    gw.fail_drain = False
    rep4 = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf,
        host_probe=probe, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_v3, suite_release=rel_v3, suite_release_lock=lock_v3,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert rep4.status == "converged"
    assert ReconcileState.load(state_path).last_known_good["chat"].generation == 3


def test_two_engines_sharing_journal_with_different_state_files_serialize_and_preserve_inflight_candidate(
    tmp_path: Path,
) -> None:
    """Two engines sharing a journal dir with different state files serialize on journal lock & preserve candidate routes."""
    from fleet_manager.reconciler_approvals import preflight_service
    from fleet_manager.reconciler_staging import converge_candidate_with_journal
    from fleet_manager.suite_release import verify_suite_release

    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    empty_m = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    m_v1 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    jf = _journal_factory(tmp_path)
    state_a = tmp_path / "state-a.json"
    state_b = tmp_path / "state-b.json"
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)

    engine_a = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf,
        state=_admitted_state(empty_m), state_path=state_a,
    )
    engine_b = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf,
        state=_admitted_state(empty_m), state_path=state_b,
    )
    # Both engines resolve the SAME shared journal lock path despite different state files.
    locks_a, bind_a = engine_a._resolve_lifecycle_lock_paths(dry_run=False)
    locks_b, bind_b = engine_b._resolve_lifecycle_lock_paths(dry_run=False)
    assert (tmp_path.resolve() / ".reconcile.lock") in (set(locks_a) & set(locks_b))
    assert bind_a == bind_b == (tmp_path.resolve() / ".controller-state-binding.json")

    # Plain-callable journal_factory without journal_dir or explicit lock_path fails closed!
    plain_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=lambda machine: jf(machine),
        state=_admitted_state(empty_m),
        state_path=tmp_path / "plain-state.json",
    )
    with pytest.raises(PlanError, match="journal_dir|lock_path"):
        plain_engine.reconcile(
            candidate_manifest=m_v1,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )

    # Sequential two-engine test: engine A completes R2 on state-a.json -> binds journal dir to
    # state-a.json -> engine B attempting to use state-b.json against the same journal dir is
    # rejected BEFORE reading stale state, admitting R1, or deploying with prior_lkg=None!
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=_priv, pub_b64=_pub)
    m_v2 = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    seq_dir = tmp_path / "seq-shared"
    seq_dir.mkdir()
    seq_jf = _journal_factory(seq_dir)
    seq_events_a: list[str] = []
    seq_events_b: list[str] = []
    seq_a = ReconcileEngine(
        gateway=FakeGatewayAdapter(seq_events_a),
        komodo=FakeKomodoAdapter(seq_events_a, journal_dir=seq_dir),
        journal_factory=seq_jf,
        state=_admitted_state(empty_m),
        state_path=seq_dir / "state-a.json",
    )
    seq_b = ReconcileEngine(
        gateway=FakeGatewayAdapter(seq_events_b),
        komodo=FakeKomodoAdapter(seq_events_b, journal_dir=seq_dir),
        journal_factory=seq_jf,
        state=_admitted_state(empty_m),
        state_path=seq_dir / "state-b.json",
    )
    assert (
        seq_a.reconcile(
            candidate_manifest=m_v2,
            suite_release=rel_v2,
            suite_release_lock=lock_v2,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        ).status
        == "converged"
    )
    with pytest.raises(PlanError, match="conflicting state_path"):
        seq_b.reconcile(
            candidate_manifest=m_v1,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
        )
    assert seq_events_b == []

    # Even if an engine encounters an already-started duplicate intent in the shared journal,
    # converge_candidate_with_journal refuses blind retry WITHOUT removing the live candidate route.
    verified = verify_suite_release(rel_v1, trusted_public_keys=trusted)
    plan = preflight_service(
        "chat", m_v1["service_deployments"]["chat"], verified_release=verified, override_compat={}
    )
    from fleet_manager.reconciler_models import CandidateRouteSpec

    cand_route_id = gw.stage_candidate_route(
        CandidateRouteSpec(
            service_name="chat",
            machine="cde-1",
            slot=plan.slot,
            path_prefix=plan.path_prefix,
            generation=1,
            workload_id="chat-gen-1-slot-a",
            image=plan.image,
            vault_grants=plan.vault_grants,
            external_exposure=plan.external_exposure,
            staging_key="k1",
        )
    )
    journal = jf("cde-1")
    from fleet_manager.reconciler_journal import (
        journal_accept_named_external,
        journal_begin_external,
        physical_resource_id,
    )
    from fleet_manager.reconciler_staging import build_converge_bundle

    resource = physical_resource_id("cde-1", "chat")
    _, _, intent, _ = build_converge_bundle(
        plan=plan, verified_release=verified, resource=resource, next_gen=1,
        candidate_workload_id="chat-gen-1-slot-a", workload_slot="slot-a",
        candidate_route_id=cand_route_id, prior_lkg=None,
        authority="fleet-controller", principal="reconciler", account="fleet", staging_key="k1",
    )
    journal_accept_named_external(journal, intent, resource=resource)
    assert journal_begin_external(journal, intent) is True  # Other engine owns in-flight intent!

    cp, outcome = converge_candidate_with_journal(
        plan=plan, verified_release=verified, resource=resource, next_gen=1,
        candidate_workload_id="chat-gen-1-slot-a", workload_slot="slot-a",
        candidate_route_id=cand_route_id, prior_lkg=None,
        authority="fleet-controller", principal="reconciler", account="fleet", staging_key="k1",
        state=_admitted_state(empty_m), journal=journal, gateway=gw, komodo=komodo,
        persist_state=lambda: None, teardown_failed=lambda **_kw: None, recovered_any=False,
    )
    assert cp is None and outcome is not None and outcome.status == "refused_blind_retry"
    assert cand_route_id in gw.candidate_routes


def test_move_then_delete_with_offline_predecessor_stops_reachable_and_retains_offline(
    tmp_path: Path,
) -> None:
    """Deleting a moved service unroutes & stops reachable B while retaining offline A for retirement."""
    from fleet_manager.reconciler_models import ReconcileState

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    rel_v3, lock_v3, _, _, _ = _make_release("v2026.12.3", seed=3, priv_key=priv, pub_b64=pub_b64)
    empty_m = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    m_a = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_b = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v2["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-2")],
        )
    )
    m_del = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v3["suite_release_sha256"], services=[])
    )

    state_path = tmp_path / "move-then-delete.json"
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    jf = _journal_factory(tmp_path)

    # 1. Deploy on cde-1 (A).
    ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf,
        state=_admitted_state(empty_m), state_path=state_path,
    ).reconcile(
        candidate_manifest=m_a, suite_release=rel_v1, suite_release_lock=lock_v1,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    wid_a = ReconcileState.load(state_path).last_known_good["chat"].workload_id

    # 2. Move to cde-2 (B) while cde-1 is unreachable -> leaves deferred retirement for A.
    probe = FakeHostProbe(unreachable={"cde-1"})
    ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, host_probe=probe, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_b, suite_release=rel_v2, suite_release_lock=lock_v2,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    wid_b = ReconcileState.load(state_path).last_known_good["chat"].workload_id
    assert any(item.machine == "cde-1" and item.workload_id == wid_a for item in ReconcileState.load(state_path).pending_retirements)

    # 3. Delete chat while cde-1 is STILL unreachable -> B MUST be unrouted & stopped immediately,
    # while A's exact identity remains in pending_retirements and outcome reports unknown!
    rep_del = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, host_probe=probe, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_del, suite_release=rel_v3, suite_release_lock=lock_v3,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert rep_del.outcomes[0].status == "unknown"
    assert "chat" not in gw.serving_routes
    assert any(wid == wid_b for _, _, wid, _ in komodo.stopped_services)
    saved_del = ReconcileState.load(state_path)
    assert "chat" not in saved_del.last_known_good
    assert any(item.machine == "cde-1" and item.workload_id == wid_a for item in saved_del.pending_retirements)


def test_deferred_retirement_and_flipped_serving_recheck_live_serving_ownership_on_rollback(
    tmp_path: Path,
) -> None:
    """Deferred retirement and resumed flipped_serving never stop a workload Gateway is actively serving."""
    from fleet_manager.reconciler_deletion import process_pending_retirements
    from fleet_manager.reconciler_models import (
        CutoverCheckpoint,
        LiveGatewayRouteState,
        PendingRetirement,
        ReconcileState,
    )
    from fleet_manager.reconciler_ops import complete_cutover_from_checkpoint

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)

    # Simulate Gateway having rolled back to predecessor gen 1 (chat-gen-1-slot-a) during outage.
    gw.serving_routes["chat"] = ("serving-chat-g1", 1)
    gw.serving_route_overrides["chat"] = LiveGatewayRouteState(
        exists=True,
        serving_route_id="serving-chat-g1",
        generation=1,
        workload_id="chat-gen-1-slot-a",
        slot="chat-slot",
        path_prefix="/chat",
        readback_authoritative=True,
    )

    # 1. process_pending_retirements sees Gateway serving chat-gen-1-slot-a -> MUST NOT stop it!
    state = ReconcileState(
        pending_retirements=[
            PendingRetirement(
                service_name="chat",
                machine="cde-1",
                workload_id="chat-gen-1-slot-a",
                stack_id="stack-chat-gen-1-slot-a",
                generation=1,
                route_id="serving-chat-g1",
            )
        ]
    )
    completed = process_pending_retirements(
        state=state,
        komodo=komodo,
        host_states={"cde-1": "reachable"},
        persist_state=lambda: None,
        gateway=gw,
    )
    assert completed == ()
    assert len(state.pending_retirements) == 1
    assert komodo.stopped_services == []

    # 2. Resumed flipped_serving for gen 2 sees Gateway serving gen 1 -> MUST NOT stop gen 1 or commit gen 2!
    cp = CutoverCheckpoint(
        service_name="chat",
        phase="flipped_serving",
        machine="cde-2",
        generation=2,
        candidate_workload_id="chat-gen-2-slot-b",
        candidate_route_id="cand-chat-2",
        serving_route_id="serving-chat-g2",
        image="ghcr.io/example/chat@sha256:" + ("a" * 64),
        slot="chat-slot",
        path_prefix="/chat",
        state_schema_version=1,
        compatible_from=1,
        desired_digest="b" * 64,
        suite_release_sha256="c" * 64,
        predecessor_generation=1,
        predecessor_machine="cde-1",
        predecessor_workload_id="chat-gen-1-slot-a",
        predecessor_stack_id="stack-chat-gen-1-slot-a",
        predecessor_route_id="serving-chat-g1",
    )
    state2 = ReconcileState(active_cutovers={"chat": cp})
    events.clear()
    out = complete_cutover_from_checkpoint(
        cp,
        state=state2,
        gateway=gw,
        komodo=komodo,
        host_states={"cde-1": "reachable", "cde-2": "reachable"},
        persist_state=lambda: None,
        resumed_from_phase="flipped_serving",
    )
    assert out.status == "recovery_pending"
    assert out.reason == "serving-ownership-unconfirmed-before-retirement"
    assert not any(ev.startswith("gateway.drain_fence:") for ev in events)
    assert events == ["gateway.inspect_serving:chat"]
    assert komodo.stopped_services == []
    assert "chat" in state2.active_cutovers
    assert "chat" not in state2.last_known_good

    # 3. Post-drain ownership check still blocks predecessor stop if Gateway switches back during drain!
    class _SwitchBackDuringDrainGateway(FakeGatewayAdapter):
        def drain_and_fence_predecessor(
            self,
            service_name: str,
            *,
            predecessor_generation: int | None,
            active_generation: int,
        ) -> None:
            super().drain_and_fence_predecessor(
                service_name,
                predecessor_generation=predecessor_generation,
                active_generation=active_generation,
            )
            self.serving_route_overrides[service_name] = LiveGatewayRouteState(
                exists=True,
                serving_route_id="serving-chat-g1",
                generation=1,
                workload_id="chat-gen-1-slot-a",
                slot="chat-slot",
                path_prefix="/chat",
                readback_authoritative=True,
            )

    events_post: list[str] = []
    gw_post = _SwitchBackDuringDrainGateway(events_post)
    gw_post.serving_route_overrides["chat"] = LiveGatewayRouteState(
        exists=True,
        serving_route_id="serving-chat-g2",
        generation=2,
        workload_id="chat-gen-2-slot-b",
        slot="chat-slot",
        path_prefix="/chat",
        readback_authoritative=True,
    )
    komodo_post = FakeKomodoAdapter(events_post, journal_dir=tmp_path)
    state3 = ReconcileState(active_cutovers={"chat": cp})
    out_post = complete_cutover_from_checkpoint(
        cp,
        state=state3,
        gateway=gw_post,
        komodo=komodo_post,
        host_states={"cde-1": "reachable", "cde-2": "reachable"},
        persist_state=lambda: None,
        resumed_from_phase="flipped_serving",
    )
    assert out_post.status == "recovery_pending"
    assert out_post.reason == "serving-ownership-unconfirmed-before-retirement"
    assert events_post == [
        "gateway.inspect_serving:chat",
        "gateway.drain_fence:chat:prev=1->g2",
        "gateway.inspect_serving:chat",
    ]
    assert komodo_post.stopped_services == []
    assert "chat" in state3.active_cutovers
    assert "chat" not in state3.last_known_good


def test_unconfirmed_staging_pending_cleanup_retains_checkpoint_without_staging_key_lookup(
    tmp_path: Path,
) -> None:
    """Adapter without inspect/remove-by-staging-key retains staging_pending checkpoint instead of clearing it."""
    from fleet_manager.reconciler_deletion import reconcile_deletion
    from fleet_manager.reconciler_models import CutoverCheckpoint, ReconcileState

    class _OpaqueRouteOnlyGateway:
        def __init__(self) -> None:
            self.removed: list[str] = []
            self.unrouted: list[str] = []

        def stage_candidate_route(self, spec: Any) -> str:
            return "opaque-route-99"

        def remove_candidate_route(self, service_name: str, *, candidate_route_id: str) -> None:
            self.removed.append(candidate_route_id)

        def flip_serving_route(self, service_name: str, **kwargs: Any) -> str:
            return "serving-1"

        def drain_and_fence_predecessor(self, service_name: str, **kwargs: Any) -> None:
            return None

        def unroute_service(self, service_name: str, **kwargs: Any) -> None:
            self.unrouted.append(service_name)

        def inspect_serving_route(self, service_name: str, **kwargs: Any) -> Any:
            from fleet_manager.reconciler_models import LiveGatewayRouteState

            return LiveGatewayRouteState(exists=False, readback_authoritative=True)

    gw = _OpaqueRouteOnlyGateway()
    events: list[str] = []
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    cp = CutoverCheckpoint(
        service_name="chat",
        phase="staging_pending",
        machine="cde-1",
        generation=1,
        candidate_workload_id="chat-gen-1-slot-a",
        candidate_route_id="staging-key-123",
        staging_key="staging-key-123",
        image="ghcr.io/example/chat@sha256:" + ("a" * 64),
        slot="chat-slot",
        path_prefix="/chat",
        state_schema_version=1,
        compatible_from=1,
        desired_digest="b" * 64,
        suite_release_sha256="c" * 64,
    )
    state = ReconcileState(active_cutovers={"chat": cp})
    out = reconcile_deletion(
        "chat",
        state=state,
        prev_service=None,
        host_states={"cde-1": "reachable"},
        dry_run=False,
        authority="fleet-controller",
        principal="reconciler",
        account="fleet",
        gateway=cast(Any, gw),
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        persist_state=lambda: None,
    )
    assert out.status == "recovery_pending"
    assert out.reason == "candidate-route-cleanup-unconfirmed"
    assert gw.removed == []  # Never passed staging key as opaque route ID!
    assert "chat" in state.active_cutovers  # Checkpoint retained until cleanup is confirmed!

    # Same behavior MUST hold when wrapped via bind_reconcile_adapters()!
    from fleet_manager.reconciler_adapters import (
        GatewayControlPlaneAdapter,
        bind_reconcile_adapters,
    )

    bundle = bind_reconcile_adapters(
        gateway=cast(Any, gw),
        komodo=komodo,
        journal_dir=tmp_path,
    )
    assert isinstance(bundle.gateway, GatewayControlPlaneAdapter)
    assert bundle.gateway.supports_staging_key_lookup is False
    assert bundle.gateway.supports_remove_by_staging_key is False
    state_bound = ReconcileState(active_cutovers={"chat": cp})
    out_bound = reconcile_deletion(
        "chat",
        state=state_bound,
        prev_service=None,
        host_states={"cde-1": "reachable"},
        dry_run=False,
        authority="fleet-controller",
        principal="reconciler",
        account="fleet",
        gateway=bundle.gateway,
        komodo=bundle.komodo,
        journal_factory=_journal_factory(tmp_path),
        persist_state=lambda: None,
    )
    assert out_bound.status == "recovery_pending"
    assert out_bound.reason == "candidate-route-cleanup-unconfirmed"
    assert "chat" in state_bound.active_cutovers

    # When the wrapped owner implements remove_candidate_route_by_staging_key, bind_reconcile_adapters
    # forwards it and confirms cleanup cleanly!
    class _RemoveByKeyGateway(_OpaqueRouteOnlyGateway):
        def __init__(self) -> None:
            super().__init__()
            self.removed_by_key: list[tuple[str, str]] = []

        def remove_candidate_route_by_staging_key(
            self, service_name: str, *, staging_key: str
        ) -> None:
            self.removed_by_key.append((service_name, staging_key))

    gw_rk = _RemoveByKeyGateway()
    bundle_rk = bind_reconcile_adapters(
        gateway=cast(Any, gw_rk),
        komodo=komodo,
        journal_dir=tmp_path,
    )
    assert isinstance(bundle_rk.gateway, GatewayControlPlaneAdapter)
    assert bundle_rk.gateway.supports_staging_key_lookup is False
    assert bundle_rk.gateway.supports_remove_by_staging_key is True
    state_rk = ReconcileState(active_cutovers={"chat": cp})
    out_rk = reconcile_deletion(
        "chat",
        state=state_rk,
        prev_service=None,
        host_states={"cde-1": "reachable"},
        dry_run=False,
        authority="fleet-controller",
        principal="reconciler",
        account="fleet",
        gateway=bundle_rk.gateway,
        komodo=bundle_rk.komodo,
        journal_factory=_journal_factory(tmp_path),
        persist_state=lambda: None,
    )
    assert out_rk.status == "stopped_and_unrouted"
    assert gw_rk.removed_by_key == [("chat", "staging-key-123")]
    assert "chat" not in state_rk.active_cutovers


def test_readd_on_fresh_machine_avoids_reusing_pending_retirement_generation_and_workload_id(
    tmp_path: Path,
) -> None:
    """Moving A->B while A is offline, deleting on B, and re-adding on fresh C never reuses A's gen/ID."""
    from fleet_manager.reconciler_models import ReconcileState

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    rel_v3, lock_v3, _, _, _ = _make_release("v2026.12.3", seed=3, priv_key=priv, pub_b64=pub_b64)
    rel_v4, lock_v4, _, _, _ = _make_release("v2026.12.4", seed=4, priv_key=priv, pub_b64=pub_b64)

    def _docs_with_c(release_lock: str, services: list[dict[str, Any]]) -> list[dict[str, Any]]:
        docs = _fleet_docs(release_lock=release_lock, services=[])
        machine_c = copy.deepcopy(docs[1])
        machine_c["metadata"]["name"] = "cde-3"
        docs.append(machine_c)
        docs.extend(services)
        return docs

    empty_m = compile_manifest_documents(_docs_with_c(lock_v1["suite_release_sha256"], []))
    m_a = compile_manifest_documents(
        _docs_with_c(
            lock_v1["suite_release_sha256"],
            [_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    m_b = compile_manifest_documents(
        _docs_with_c(
            lock_v2["suite_release_sha256"],
            [_service_doc("chat", service_ref="services/chat", machine="cde-2")],
        )
    )
    m_del = compile_manifest_documents(_docs_with_c(lock_v3["suite_release_sha256"], []))
    m_c = compile_manifest_documents(
        _docs_with_c(
            lock_v4["suite_release_sha256"],
            [_service_doc("chat", service_ref="services/chat", machine="cde-3")],
        )
    )

    state_path = tmp_path / "abc-readd-state.json"
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    jf = _journal_factory(tmp_path)

    # 1. Deploy chat on cde-1 (A) -> generation 1.
    ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf,
        state=_admitted_state(empty_m), state_path=state_path,
    ).reconcile(
        candidate_manifest=m_a, suite_release=rel_v1, suite_release_lock=lock_v1,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    lkg_a = ReconcileState.load(state_path).last_known_good["chat"]
    assert lkg_a.generation == 1
    wid_a = lkg_a.workload_id

    # 2. Move chat to cde-2 (B) while cde-1 is offline -> defers A's gen 1 to pending_retirements.
    probe = FakeHostProbe(unreachable={"cde-1"})
    ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, host_probe=probe, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_b, suite_release=rel_v2, suite_release_lock=lock_v2,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert any(
        item.machine == "cde-1" and item.workload_id == wid_a and item.generation == 1
        for item in ReconcileState.load(state_path).pending_retirements
    )

    # 3. Delete chat on B while cde-1 is STILL offline -> stops B, keeps A's gen 1 deferred.
    ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, host_probe=probe, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_del, suite_release=rel_v3, suite_release_lock=lock_v3,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert "chat" not in ReconcileState.load(state_path).last_known_good

    # 4. Re-add chat on fresh machine cde-3 (C) while cde-1 is STILL offline -> MUST NOT reuse gen 1!
    rep_c = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, host_probe=probe, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_c, suite_release=rel_v4, suite_release_lock=lock_v4,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert rep_c.status == "converged"
    lkg_c = ReconcileState.load(state_path).last_known_good["chat"]
    assert lkg_c.machine == "cde-3"
    assert lkg_c.generation > 1
    assert lkg_c.workload_id != wid_a

    # 5. cde-1 returns -> deferred retirement stops A cleanly without mistaking C's serving identity for A's!
    probe.unreachable.discard("cde-1")
    komodo.stopped_services.clear()
    rep_return = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=jf, host_probe=probe, state_path=state_path,
    ).reconcile(
        candidate_manifest=m_c, suite_release=rel_v4, suite_release_lock=lock_v4,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert rep_return.status == "converged"
    assert ("chat", "cde-1", wid_a, True) in komodo.stopped_services
    assert all(wid != lkg_c.workload_id for _, _, wid, _ in komodo.stopped_services)
    final_state = ReconcileState.load(state_path)
    assert final_state.pending_retirements == []
    assert final_state.last_known_good["chat"].workload_id == lkg_c.workload_id


def test_live_reconcile_requires_durable_state_path_while_dry_run_allows_ephemeral(
    tmp_path: Path,
) -> None:
    """Live reconcile fails closed without state_path; dry_run=True still permits ephemeral state."""
    rel_v1, lock_v1, trusted, _priv, _pub = _make_release("v2026.12.1", seed=1)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v1["suite_release_sha256"], services=[])
    )
    cand_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    ephemeral_engine = ReconcileEngine(
        gateway=gw,
        komodo=komodo,
        journal_factory=_journal_factory(tmp_path),
        state=_admitted_state(prev_manifest),
        state_path=None,
    )
    with pytest.raises(PlanError, match="durable state_path"):
        ephemeral_engine.reconcile(
            previous_manifest=prev_manifest,
            candidate_manifest=cand_manifest,
            suite_release=rel_v1,
            suite_release_lock=lock_v1,
            trusted_public_keys=trusted,
            source_revision=REV_2,
            dry_run=False,
        )
    assert events == []
    assert gw.serving_routes == {}
    assert komodo.converge_requests == []

    dry_rep = ephemeral_engine.reconcile(
        previous_manifest=prev_manifest,
        candidate_manifest=cand_manifest,
        suite_release=rel_v1,
        suite_release_lock=lock_v1,
        trusted_public_keys=trusted,
        source_revision=REV_2,
        dry_run=True,
    )
    assert dry_rep.status == "dry_run_ok"
    assert events == []


def test_live_delete_with_only_unreachable_host_revokes_gateway_routes_and_preserves_state(
    tmp_path: Path,
) -> None:
    """Deleting a service on an unreachable sole host still revokes Gateway routes and preserves state/volumes."""
    from fleet_manager.reconciler_models import (
        CandidateRouteSpec,
        CutoverCheckpoint,
        ReconcileState,
    )

    rel_v1, lock_v1, trusted, priv, pub_b64 = _make_release("v2026.12.1", seed=1)
    rel_v2, lock_v2, _, _, _ = _make_release("v2026.12.2", seed=2, priv_key=priv, pub_b64=pub_b64)
    prev_manifest = compile_manifest_documents(
        _fleet_docs(
            release_lock=lock_v1["suite_release_sha256"],
            services=[_service_doc("chat", service_ref="services/chat", machine="cde-1")],
        )
    )
    del_manifest = compile_manifest_documents(
        _fleet_docs(release_lock=lock_v2["suite_release_sha256"], services=[])
    )
    state_path = tmp_path / "unreachable-del.json"
    seed_state = _admitted_state(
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
                machine="cde-1",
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
    seed_state.save(state_path)

    events: list[str] = []
    gw = FakeGatewayAdapter(events)
    gw.serving_routes["chat"] = ("serving-chat-g1", 1)
    gw.candidate_routes["cand-chat-2"] = CandidateRouteSpec(
        service_name="chat",
        machine="cde-1",
        generation=2,
        workload_id="chat-gen-2-slot-b",
        image=rel_v2["services"]["services/chat"]["image"],
        slot="chat-slot",
        path_prefix="/chat",
        vault_grants=(),
    )
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    probe = FakeHostProbe(unreachable={"cde-1"})

    # Dry-run must NOT mutate Gateway routes when host is unreachable.
    dry_rep = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=_journal_factory(tmp_path),
        host_probe=probe, state=seed_state,
    ).reconcile(
        previous_manifest=prev_manifest, candidate_manifest=del_manifest,
        suite_release=rel_v2, suite_release_lock=lock_v2,
        trusted_public_keys=trusted, source_revision=REV_2, dry_run=True,
    )
    assert dry_rep.outcomes[0].status == "unknown"
    assert gw.unrouted == []
    assert gw.removed_candidates == []

    # Live delete revokes BOTH candidate and serving routes even though cde-1 is unreachable,
    # while retaining LKG + checkpoint for deferred stop and preserving volumes.
    live_rep = ReconcileEngine(
        gateway=gw, komodo=komodo, journal_factory=_journal_factory(tmp_path),
        host_probe=probe, state_path=state_path,
    ).reconcile(
        previous_manifest=prev_manifest, candidate_manifest=del_manifest,
        suite_release=rel_v2, suite_release_lock=lock_v2,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert live_rep.status == "converged_with_unknown_hosts"
    out = live_rep.outcomes[0]
    assert out.status == "unknown"
    assert out.reason == "host-unreachable-never-treated-as-absent"
    assert out.volumes_preserved is True
    assert out.volumes_deleted is False
    assert ("chat", "cand-chat-2") in gw.removed_candidates
    assert gw.unrouted == ["chat"]
    assert "chat" not in gw.serving_routes
    assert komodo.stopped_services == []
    persisted = ReconcileState.load(state_path)
    assert "chat" in persisted.last_known_good
    assert "chat" in persisted.active_cutovers

    # Gateway timeout during unreachable-host unroute returns recovery_pending cleanly.
    class _TimeoutUnrouteGateway(FakeGatewayAdapter):
        def unroute_service(self, service_name: str, *, slot: str | None, path_prefix: str | None) -> None:
            raise TimeoutError("gateway unroute timed out")

    to_dir = tmp_path / "timeout-unroute"
    to_dir.mkdir()
    to_state = to_dir / "state.json"
    seed_state.save(to_state)
    to_rep = ReconcileEngine(
        gateway=_TimeoutUnrouteGateway([]),
        komodo=FakeKomodoAdapter([], journal_dir=to_dir),
        journal_factory=_journal_factory(to_dir),
        host_probe=probe,
        state_path=to_state,
    ).reconcile(
        previous_manifest=prev_manifest, candidate_manifest=del_manifest,
        suite_release=rel_v2, suite_release_lock=lock_v2,
        trusted_public_keys=trusted, source_revision=REV_2,
    )
    assert to_rep.status == "partial_failure"
    assert to_rep.outcomes[0].status == "recovery_pending"
    assert to_rep.outcomes[0].reason == "gateway-unroute-timeout-host-unreachable"
    assert to_rep.outcomes[0].volumes_preserved is True
    assert to_rep.outcomes[0].volumes_deleted is False


def test_unknown_delete_recovery_identity_mismatch_retains_unknown_without_stopping_replacement(
    tmp_path: Path,
) -> None:
    """UNKNOWN delete recovery rejects mismatched replacement readback and never stops the replacement."""
    from fleet_manager.planning import digest
    from fleet_manager.reconciler_approvals import delete_operation_id
    from fleet_manager.reconciler_journal import (
        intent_from_dict,
        journal_accept_named_external,
        journal_begin_external,
        journal_retain_evidence,
        physical_resource_id,
        recover_prior_operation,
    )

    jf = _journal_factory(tmp_path)
    journal = jf("cde-1")
    resource = physical_resource_id("cde-1", "chat")
    delete_effect = {
        "action": "delete",
        "service_name": "chat",
        "machine": "cde-1",
        "resource": resource,
        "generation": 2,
        "workloads": [{"workload_id": "chat-gen-1-slot-a", "stack_id": "stack-chat-gen-1-slot-a"}],
        "slot": "chat-slot",
        "path_prefix": "/chat",
        "preserve_volumes": True,
        "disable_auto_update": True,
    }
    dep_digest = digest(delete_effect)
    op_id = delete_operation_id("chat", generation=2, deployment_digest=dep_digest)
    intent = intent_from_dict(
        {
            "schema": "fleet-manager.operation-intent",
            "version": 1,
            "operation": op_id,
            "authority": "fleet-controller",
            "principal": "reconciler",
            "account": "fleet",
            "target": "cde-1",
            "generation": 2,
            "command": "manager.converge",
            "parameters": {"deployment": dep_digest},
        }
    )
    journal_accept_named_external(journal, intent, resource=resource)
    journal_retain_evidence(journal, intent, name="intended-effect", evidence=delete_effect)
    assert journal_begin_external(journal, intent) is True

    # Simulate readback returning a newer replacement workload/stack identity.
    events: list[str] = []
    komodo = FakeKomodoAdapter(events, journal_dir=tmp_path)
    komodo.live_state["chat-gen-1-slot-a"] = LiveKomodoState(
        exists=True,
        workload_id="chat-gen-3-slot-b",
        stack_id="stack-chat-gen-3-slot-b",
        generation=3,
        readback_authoritative=True,
    )
    rec = recover_prior_operation(
        journal, komodo, resource=resource, machine="cde-1", service_name="chat"
    )
    assert rec.blocker == "delete-recovery-identity-mismatch-fence-kept-unknown"
    assert rec.settled_status is None
    assert komodo.stopped_services == []








