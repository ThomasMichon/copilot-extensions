"""Explicit legacy recovery retains ordinary finalization and ownership gates."""

from __future__ import annotations

from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import pytest
import yaml

from agent_worktrees import claimant, context_cli, execution_spaces, finalize, finalize_cli
from agent_worktrees import git_ops, retired_owner_finalization as recovery, tracking
from agent_worktrees import status_monitor_runtime, tracking_write
from agent_worktrees import output, procs, session_liveness, sessions
from agent_worktrees.finalize_lock import FinalizeLock
from agent_worktrees.tracking_claims import ClaimRef, canonicalize_ref, format_claim_ref
from pr_test_helpers import _git
from test_local_worktree_authority import local_worktree  # noqa: F401


pytestmark = pytest.mark.usefixtures("git_only_mux")


@pytest.fixture
def local_git_checkout(tmp_path: Path) -> tuple[Path, Path]:
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    _git("init", "--template=", "-b", "master", cwd=anchor)
    _git("-c", "user.name=Example", "-c", "user.email=example@example.com",
         "commit", "--allow-empty", "-m", "fixture", cwd=anchor)
    checkout = tmp_path / "worktrees" / "old-host-worktree"
    _git("worktree", "add", "-b", "worktree/example", str(checkout), cwd=anchor)
    return anchor, checkout


@pytest.fixture
def retired(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    fixture: SimpleNamespace = request.getfixturevalue("local_worktree")
    fixture.data.pop("creation_nonce")
    fixture.data["resources"] = []
    fixture.data["owner_ref"] = "old-host/example/retired-parent"
    fixture.ledger.write_text(yaml.safe_dump(fixture.data), encoding="utf-8")
    fixture.parent = fixture.ledger.parent / "retired-parent.yaml"
    fixture.parent_data = {
        **fixture.data, "worktree_id": "retired-parent", "status": "archived",
        "owner_ref": None, "branch": "worktree/retired-parent",
        "worktree_path": str(fixture.checkout.parent / "retired-parent"),
        "resources": [{
            "kind": "worktree", "ref": f"old-host/example/{fixture.checkout.name}",
            "state": "abandoned", "created_at": "2026-01-01T00:00:00",
        }],
    }
    fixture.parent.write_text(yaml.safe_dump(fixture.parent_data), encoding="utf-8")
    fixture.config = fixture.load()
    fixture.claimant_death_probe = claimant._confirmed_record_death
    monkeypatch.setattr(claimant, "_confirmed_record_death", lambda record, config: False)
    monkeypatch.setattr(finalize, "_has_live_session", lambda record: False)
    monkeypatch.setattr(sessions, "mux_status_many", lambda *a, **k: {})
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda path: None)
    monkeypatch.setattr(finalize, "_warn_of_codespace_claims_for_worktree", lambda *a: None)
    monkeypatch.setattr(finalize, "_warn_of_dev_slot_claims_for_worktree", lambda *a: None)
    return fixture


def _run(fixture: SimpleNamespace, **changes: Any) -> int:
    options = dict(
        worktree_id=fixture.checkout.name, worktree_id_flag=None, config=None, json=True,
        dry_run=False, abandon=False, handoff_to=None, force_open_pr=False,
        explain_landing=False, recover_retired_owner=fixture.data["owner_ref"],
    )
    options.update(changes)
    return finalize_cli.cmd_finalize(Namespace(**options))


def test_explicit_recovery_removes_landed_legacy_child_on_actual_branch(retired: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    _git("switch", "-c", "reviewed-topic", cwd=retired.checkout)
    parent = retired.parent.read_bytes()
    assert _run(retired, recover_retired_owner=None) == 1
    assert _run(retired) == 0
    assert not retired.checkout.exists()
    assert str(retired.checkout) not in _git("worktree", "list", "--porcelain", cwd=retired.anchor)
    assert not git_ops.ref_exists("refs/heads/reviewed-topic", cwd=retired.anchor)
    assert retired.parent.read_bytes() == parent
    child = tracking.load_record(retired.ledger)
    assert child.owner_ref == retired.data["owner_ref"]
    assert not child.receiving_allocation_present
    assert "parent-obligation settlement is unconfirmed" not in capsys.readouterr().err


@pytest.mark.parametrize("source", ["dirty", "unlanded"])
def test_recovery_preserves_unfinished_source(retired: SimpleNamespace, source: str) -> None:
    pending = retired.checkout / "unfinished.txt"
    pending.write_text("keep\n", encoding="utf-8")
    if source == "unlanded":
        _git("add", "unfinished.txt", cwd=retired.checkout)
        _git("-c", "user.name=Example", "-c", "user.email=example@example.com",
             "commit", "-m", "unfinished", cwd=retired.checkout)
    assert _run(retired) == 1
    assert pending.read_text(encoding="utf-8") == "keep\n"


@pytest.mark.parametrize("fault", [
    "active", "present", "missing-claim", "held-claim", "reserved-claim", "duplicate-claim", "producer-claim",
    "malformed-parent",
])
def test_recovery_refuses_unproven_original_custody_without_writes(
    retired: SimpleNamespace, fault: str,
) -> None:
    parent = retired.parent_data
    if fault == "active":
        parent["status"] = "active"
    elif fault == "present":
        Path(parent["worktree_path"]).mkdir()
    elif fault == "missing-claim":
        parent["resources"] = []
    elif fault == "held-claim":
        parent["resources"][0]["state"] = "active"
    elif fault == "reserved-claim":
        parent["resources"][0]["handoff_bundle"] = "other-bundle"
    elif fault == "duplicate-claim":
        parent["resources"].append(dict(parent["resources"][0]))
    elif fault == "producer-claim":
        parent["resources"][0]["producer"] = {"namespace": "unknown"}
    retired.parent.write_text(yaml.safe_dump(parent), encoding="utf-8")
    if fault == "malformed-parent":
        retired.parent.write_text("resources: [\n", encoding="utf-8")
    before = retired.ledger.read_bytes(), retired.parent.read_bytes()
    assert _run(retired) == 1
    assert (retired.ledger.read_bytes(), retired.parent.read_bytes()) == before
    assert retired.checkout.exists()


@pytest.mark.parametrize("alive", [True, None])
def test_recovery_keeps_live_and_unknown_parent(
    retired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, alive: bool | None,
) -> None:
    monkeypatch.setattr(claimant, "_confirmed_record_death", lambda record, config: alive)
    before = retired.ledger.read_bytes(), retired.parent.read_bytes()
    assert _run(retired) == 1
    assert (retired.ledger.read_bytes(), retired.parent.read_bytes()) == before


@pytest.mark.parametrize("subject", ["parent", "child"])
def test_recovery_is_scoped_and_rechecks_incarnation(retired: SimpleNamespace, subject: str) -> None:
    record = tracking.load_record(retired.ledger)
    with recovery.scope(record.worktree_id, retired.config, record.owner_ref):
        execution_spaces.require_record_mutation(record, retired.config)
        path, data = (
            (retired.parent, retired.parent_data) if subject == "parent"
            else (retired.ledger, retired.data)
        )
        data["creation_nonce"] = "replacement"
        path.write_text(yaml.safe_dump(data), encoding="utf-8")
        record = tracking.load_record(retired.ledger)
        with pytest.raises(execution_spaces.ExecutionSpaceError):
            execution_spaces.require_record_mutation(record, retired.config)
    with pytest.raises(execution_spaces.ExecutionSpaceError, match="original receiving allocation"):
        execution_spaces.require_record_mutation(record, retired.config)


def test_recovery_dry_run_and_override_rejection_do_not_write(retired: SimpleNamespace) -> None:
    before = retired.ledger.read_bytes(), retired.parent.read_bytes()
    assert _run(retired, dry_run=True) == 0
    assert _run(retired, force_open_pr=True) == 2
    assert (retired.ledger.read_bytes(), retired.parent.read_bytes()) == before


def test_removal_excludes_parent_claim_writers(retired: SimpleNamespace) -> None:
    def try_writer() -> bool:
        with tracking._RecordLock(retired.parent, blocking=False, require_sidecar=True) as lock:
            return lock.acquired

    record = tracking.load_record(retired.ledger)
    with recovery.scope(record.worktree_id, retired.config, record.owner_ref):
        with recovery.removal_guard(retired.ledger), ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(try_writer).result(timeout=2) is False
    assert try_writer() is True


def test_selected_runtime_advertises_its_recovery_parser(retired: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    from agent_worktrees import __main__ as cli

    assert context_cli.cmd_get(Namespace(key="finalize-recovery")) == 0
    declared = json.loads(capsys.readouterr().out)
    args = cli.build_parser().parse_args([
        "finalize", retired.checkout.name, declared["retired_owner"]["option"],
        retired.data["owner_ref"], "--dry-run",
    ])
    assert finalize_cli.cmd_finalize(args) == 0


def test_recovery_rechecks_absence_when_ordinary_custody_becomes_valid(
    retired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import retained_checkout

    record = tracking.load_record(retired.ledger)
    with recovery.scope(record.worktree_id, retired.config, record.owner_ref):
        Path(retired.parent_data["worktree_path"]).mkdir()
        monkeypatch.setattr(retained_checkout, "resolve_owner", lambda *a, **k: retired.parent)
        with pytest.raises(execution_spaces.ExecutionSpaceError):
            execution_spaces.require_record_mutation(record, retired.config)


@pytest.mark.parametrize("after_admission", [False, True])
@pytest.mark.parametrize("metadata", [{"producer": {"namespace": "unknown"}}, {"future": "opaque"}])
@pytest.mark.parametrize("canonical", [False, True])
def test_recovery_rejects_mixed_duplicate_claims(
    retired: SimpleNamespace, after_admission: bool, metadata: dict[str, Any], canonical: bool,
) -> None:
    from contextlib import nullcontext

    record = tracking.load_record(retired.ledger)
    scope = recovery.scope(record.worktree_id, retired.config, record.owner_ref)
    with scope if after_admission else nullcontext():
        ref = retired.parent_data["resources"][0]["ref"]
        retired.parent_data["resources"].append({
            **retired.parent_data["resources"][0], **metadata, "state": "active",
            "ref": canonicalize_ref("worktree", ref) if canonical else ref,
        })
        retired.parent.write_text(yaml.safe_dump(retired.parent_data), encoding="utf-8")
        if after_admission:
            with pytest.raises(execution_spaces.ExecutionSpaceError):
                execution_spaces.require_record_mutation(record, retired.config)
        else:
            assert _run(retired) == 1
        assert retired.checkout.exists()


@pytest.mark.parametrize("session_claim", [False, True])
def test_recovery_keeps_session_settlement_inside_admitted_process(
    retired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, session_claim: bool,
) -> None:
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "recovery-session")
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: True)
    if session_claim:
        record = tracking.load_record(retired.ledger)
        retired.data["resources"].append({
            "kind": "session", "state": "active",
            "ref": format_claim_ref(
                record.execution_machine, record.repo, record.worktree_id,
                session="recovery-session",
            ),
        })
        retired.ledger.write_text(yaml.safe_dump(retired.data), encoding="utf-8")

    def daemon(*args: Any, **kwargs: Any) -> None:
        pytest.fail("process-local recovery admission must not be sent to a resident daemon")

    monkeypatch.setattr(tracking_write, "dispatch", daemon)
    assert _run(retired) == 0
    assert not retired.checkout.exists()
    if session_claim:
        assert tracking.load_record(retired.ledger).resources[0].state == "at-rest"


def test_recovery_uses_the_qualified_retired_parent_for_inactivity(
    retired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claimant, "_confirmed_record_death", retired.claimant_death_probe)
    assert claimant.local_claimant_alive(retired.data["owner_ref"]) is None
    assert _run(retired) == 0


@pytest.mark.parametrize("probe", ["live", "unknown"])
def test_recovery_checks_actual_parent_binding_probe(
    retired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, probe: str,
) -> None:
    from agent_worktrees import reclaim

    retired.parent_data["sessions"] = [{"session_id": "parent-session", "name": "parent"}]
    retired.parent.write_text(yaml.safe_dump(retired.parent_data), encoding="utf-8")
    seen = []

    def bindings(
        *, worktree_id: str, session_ids: list[str], strict: bool = False,
        worktree_path: str = "",
    ) -> list[dict[str, str]]:
        seen.append((worktree_id, session_ids, strict))
        if probe == "unknown":
            raise OSError("native binding observation unavailable")
        return [{"session_id": "parent-session", "homing": "bare"}]

    monkeypatch.setattr(reclaim, "resolve_bound_copilots", bindings)
    monkeypatch.setattr(sessions, "mux_status_many", lambda *a, **k: {})
    before = retired.ledger.read_bytes(), retired.parent.read_bytes()
    assert _run(retired) == 1
    assert seen == [("retired-parent", ["parent-session"], True)]
    assert (retired.ledger.read_bytes(), retired.parent.read_bytes()) == before
    assert retired.checkout.exists()


@pytest.mark.parametrize("subject", ["child", "parent"])
@pytest.mark.parametrize("damage", ["yaml", "list", "branch", "worktree_id"])
def test_recovery_malformed_record_is_a_json_refusal(
    retired: SimpleNamespace, subject: str, damage: str,
) -> None:
    path, data = (
        (retired.ledger, retired.data) if subject == "child"
        else (retired.parent, retired.parent_data)
    )
    if damage in {"branch", "worktree_id"}:
        del data[damage]
        text = yaml.safe_dump(data)
    else:
        text = "resources: [\n" if damage == "yaml" else "- incomplete\n"
    path.write_text(text, encoding="utf-8")
    before = retired.ledger.read_bytes(), retired.parent.read_bytes()
    with output.capture_json_output() as captured:
        assert _run(retired) == 1
    response = json.loads(captured.getvalue())
    assert response["error"]
    assert (retired.ledger.read_bytes(), retired.parent.read_bytes()) == before
    assert retired.checkout.exists()


def test_recovery_retries_a_freeze_after_original_custody_is_restored(
    retired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    acquire = FinalizeLock.acquire
    changed = False

    def invalidate_after_freeze(lock: FinalizeLock) -> Any:
        nonlocal changed
        result = acquire(lock)
        if not changed:
            changed = True
            retired.parent_data["status"] = "active"
            retired.parent.write_text(yaml.safe_dump(retired.parent_data), encoding="utf-8")
        return result

    monkeypatch.setattr(FinalizeLock, "acquire", invalidate_after_freeze)
    head = _git("rev-parse", "HEAD", cwd=retired.checkout)
    assert _run(retired) == 1
    assert tracking.load_record(retired.ledger).status == "finalizing"
    assert _git("rev-parse", "HEAD", cwd=retired.checkout) == head
    retired.parent_data["status"] = "archived"
    retired.parent.write_text(yaml.safe_dump(retired.parent_data), encoding="utf-8")
    assert _run(retired) == 0
    assert not retired.checkout.exists()
    assert tracking.load_record(retired.ledger).status == "finalized"


@pytest.fixture
def orphaned(retired: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    retired.parent.unlink()
    retired.local_machine = tracking.load_record(retired.ledger).execution_machine
    retired.data["owner_ref"] = f"{retired.local_machine}/example/retired-parent"
    retired.ledger.write_text(yaml.safe_dump(retired.data), encoding="utf-8")
    monkeypatch.setattr(sessions, "has_mux_session", lambda *a, **k: False)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda session_id: "dead")
    return retired


def _doctor(fixture: SimpleNamespace, *extra: str) -> tuple[int, dict[str, Any]]:
    from agent_worktrees import __main__ as cli, maintenance_cli

    args = cli.build_parser().parse_args([
        "doctor", "--repair-orphaned-owner", fixture.checkout.name, "--json", *extra,
    ])
    with output.capture_json_output() as captured:
        code = maintenance_cli.cmd_doctor(args)
    return code, json.loads(captured.getvalue())


def _repair_files(fixture: SimpleNamespace) -> list[Path]:
    return sorted(fixture.ledger.parent.glob(f"{fixture.ledger.name}.orphaned-owner-*"))


def test_orphaned_owner_repair_reports_fixes_then_plain_finalize_applies(
    orphaned: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    original = orphaned.ledger.read_bytes()
    assert _run(orphaned, recover_retired_owner=None) == 1
    assert "proven local parent" in capsys.readouterr().err
    code, report = _doctor(orphaned)
    assert report["error"] is None
    assert (code, report["repairable"], report["repaired"]) == (0, True, False)
    assert report["evidence"]["owner_ref"] == orphaned.data["owner_ref"]
    assert orphaned.ledger.read_bytes() == original and not _repair_files(orphaned)

    code, report = _doctor(orphaned, "--fix")
    assert (code, report["repaired"]) == (0, True)
    child = tracking.load_record(orphaned.ledger)
    assert child.owner_ref is None and child.worktree_id == orphaned.checkout.name
    backup, audit = (orphaned.ledger.parent / report["backup"], orphaned.ledger.parent / report["audit"])
    assert backup.read_bytes() == original
    assert json.loads(audit.read_text(encoding="utf-8"))["evidence"]["owner_ref"] == orphaned.data["owner_ref"]
    assert orphaned.checkout.exists() and not orphaned.parent.exists()

    assert _run(orphaned, recover_retired_owner=None) == 0
    assert not orphaned.checkout.exists()


@pytest.mark.parametrize(("fault", "reason"), [
    ("archived-record", "parent tracking state is still present (retired-parent.yaml)"),
    ("parent-lock", "parent tracking state is still present (retired-parent.lock)"),
    ("parent-checkout", "parent checkout still exists"),
    ("parent-branch", "parent branch worktree/retired-parent still exists"),
    ("other-machine", "another machine or execution space"),
    ("unresolvable-project", "owner project is not locally resolvable"),
    ("live-terminal", "live terminal session"),
    ("unknown-terminal", "terminal-session absence cannot be proven"),
    ("live-controller-session", "controlling parent session is still live"),
    ("unknown-controller-session", "cannot be proven inactive"),
])
def test_orphaned_owner_repair_refuses_unproven_absence_without_writes(
    orphaned: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str, reason: str,
) -> None:
    if fault == "archived-record":
        orphaned.parent.write_text(yaml.safe_dump(orphaned.parent_data), encoding="utf-8")
    elif fault == "parent-lock":
        orphaned.parent.with_suffix(".lock").write_text("held-by-writer", encoding="utf-8")
    elif fault == "parent-checkout":
        Path(orphaned.parent_data["worktree_path"]).mkdir()
    elif fault == "parent-branch":
        _git("branch", "worktree/retired-parent", cwd=orphaned.anchor)
    elif fault in {"other-machine", "unresolvable-project"}:
        orphaned.data["owner_ref"] = (
            "other-host/example/retired-parent" if fault == "other-machine"
            else f"{orphaned.local_machine}/missing-project/retired-parent"
        )
        orphaned.ledger.write_text(yaml.safe_dump(orphaned.data), encoding="utf-8")
    elif fault == "live-terminal":
        monkeypatch.setattr(sessions, "has_mux_session", lambda *a, **k: True)
    elif fault == "unknown-terminal":
        def unavailable(*args: Any, **kwargs: Any) -> bool:
            raise OSError("terminal multiplexer observation unavailable")

        monkeypatch.setattr(sessions, "has_mux_session", unavailable)
    else:
        orphaned.data["parent_session"] = "11111111-2222-4333-8444-555555555555"
        orphaned.ledger.write_text(yaml.safe_dump(orphaned.data), encoding="utf-8")
        state = "live" if fault == "live-controller-session" else "unknown"
        monkeypatch.setattr(session_liveness, "session_liveness", lambda session_id: state)
    before = orphaned.ledger.read_bytes()
    for extra in ((), ("--fix",)):
        code, report = _doctor(orphaned, *extra)
        assert code == 1 and reason in report["error"] and not report["repaired"]
    assert orphaned.ledger.read_bytes() == before and not _repair_files(orphaned)
    assert orphaned.checkout.exists()


def _legacy_owner(
    fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    resolved: Callable[[SimpleNamespace], Path | None],
) -> list[ClaimRef]:
    from agent_worktrees import legacy_wsl_record_locality

    fixture.data["owner_ref"] = "legacy-host-label/example/retired-parent"
    fixture.ledger.write_text(yaml.safe_dump(fixture.data), encoding="utf-8")
    probes: list[ClaimRef] = []

    def resolve(ref: ClaimRef, config: object) -> Path | None:
        probes.append(ref)
        return resolved(fixture)

    monkeypatch.setattr(legacy_wsl_record_locality, "resolve_legacy_wsl_owner_ref", resolve)
    return probes


def test_orphaned_owner_repair_accepts_resolved_legacy_wsl_owner_label(
    orphaned: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    probes = _legacy_owner(orphaned, monkeypatch, lambda fixture: fixture.ledger)
    code, report = _doctor(orphaned)
    assert (code, report["error"], report["repairable"]) == (0, None, True)
    assert report["evidence"]["owner_locality"] == "legacy alias of current execution space"
    assert [(p.machine, p.project, p.worktree_id) for p in probes] == [
        ("legacy-host-label", "example", orphaned.checkout.name),
    ]
    code, report = _doctor(orphaned, "--fix")
    assert (code, report["repaired"]) == (0, True)
    assert tracking.load_record(orphaned.ledger).owner_ref is None
    assert _run(orphaned, recover_retired_owner=None) == 0


@pytest.mark.parametrize("resolved", [
    lambda fixture: None,
    lambda fixture: fixture.ledger.parent / "some-other-record.yaml",
], ids=["unresolved", "other-record"])
def test_orphaned_owner_repair_refuses_unproven_legacy_owner_label(
    orphaned: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    resolved: Callable[[SimpleNamespace], Path | None],
) -> None:
    probes = _legacy_owner(orphaned, monkeypatch, resolved)
    before = orphaned.ledger.read_bytes()
    for extra in ((), ("--fix",)):
        code, report = _doctor(orphaned, *extra)
        assert code == 1 and "another machine or execution space" in report["error"]
    assert probes and orphaned.ledger.read_bytes() == before and not _repair_files(orphaned)


def _shared_legacy_label(fixture: SimpleNamespace, owner_machine: str, **raw: Any) -> None:
    for key in ("machine_identity_version", "environment", "execution_machine"):
        fixture.data.pop(key, None)
    fixture.data.update(raw)
    fixture.data["owner_ref"] = f"{owner_machine}/example/retired-parent"
    fixture.ledger.write_text(yaml.safe_dump(fixture.data), encoding="utf-8")


def test_orphaned_owner_repair_accepts_owner_label_shared_with_local_child(
    orphaned: SimpleNamespace,
) -> None:
    _shared_legacy_label(orphaned, orphaned.data["machine"].upper())
    code, report = _doctor(orphaned)
    assert (code, report["error"], report["repairable"]) == (0, None, True)
    assert report["evidence"]["owner_locality"] == "legacy label shared with the proven-local child record"
    code, report = _doctor(orphaned, "--fix")
    assert (code, report["repaired"]) == (0, True)
    assert tracking.load_record(orphaned.ledger).owner_ref is None
    assert _run(orphaned, recover_retired_owner=None) == 0


@pytest.mark.parametrize("fault", ["different-label", "foreign-execution-identity", "other-platform"])
def test_orphaned_owner_repair_refuses_unshared_or_foreign_child_label(
    orphaned: SimpleNamespace, fault: str,
) -> None:
    if fault == "different-label":
        _shared_legacy_label(orphaned, "foreign-host")
    elif fault == "foreign-execution-identity":
        orphaned.data["owner_ref"] = f"{orphaned.data['machine']}/example/retired-parent"
        orphaned.ledger.write_text(yaml.safe_dump(orphaned.data), encoding="utf-8")
    else:
        other = "linux" if orphaned.data["platform"] != "linux" else "windows"
        _shared_legacy_label(orphaned, orphaned.data["machine"], platform=other)
    before = orphaned.ledger.read_bytes()
    for extra in ((), ("--fix",)):
        code, report = _doctor(orphaned, *extra)
        assert code == 1 and not report["repaired"] and report["error"]
        if fault != "other-platform":
            assert "another machine or execution space" in report["error"]
    assert orphaned.ledger.read_bytes() == before and not _repair_files(orphaned)


def test_orphaned_owner_repair_reports_but_keeps_unheld_lock_and_empty_sidecar(
    orphaned: SimpleNamespace,
) -> None:
    lock = orphaned.parent.with_suffix(".lock")
    lock.write_bytes(b"")
    sidecar = orphaned.parent.with_suffix("")
    (sidecar / "handoff" / "nested").mkdir(parents=True)
    code, report = _doctor(orphaned)
    assert (code, report["error"], report["repairable"]) == (0, None, True)
    assert report["evidence"]["residual_parent_artifacts"] == [
        "retired-parent/ (empty directories only)", "retired-parent.lock (empty, unheld)",
    ]
    code, report = _doctor(orphaned, "--fix")
    assert (code, report["repaired"]) == (0, True)
    assert lock.read_bytes() == b"" and (sidecar / "handoff" / "nested").is_dir()


@pytest.mark.parametrize("fault", ["held-lock", "sidecar-file", "sidecar-link"])
def test_orphaned_owner_repair_refuses_live_parent_residue(
    orphaned: SimpleNamespace, fault: str,
) -> None:
    import threading

    lock = orphaned.parent.with_suffix(".lock")
    lock.write_bytes(b"")
    sidecar = orphaned.parent.with_suffix("")
    (sidecar / "handoff").mkdir(parents=True)
    release, ready, holder = threading.Event(), threading.Event(), None
    if fault == "held-lock":
        def hold() -> None:
            with tracking._RecordLock(orphaned.parent, require_sidecar=True):
                ready.set()
                release.wait(30)

        holder = threading.Thread(target=hold)
        holder.start()
        assert ready.wait(30)
        reason = "retired-parent.lock is currently held"
    elif fault == "sidecar-file":
        (sidecar / "handoff" / "brief.md").write_text("pending", encoding="utf-8")
        reason = "(retired-parent/)"
    else:
        try:
            (sidecar / "handoff" / "link").symlink_to(orphaned.checkout, target_is_directory=True)
        except OSError:
            pytest.skip("symlinks unavailable")
        reason = "(retired-parent/)"
    before = orphaned.ledger.read_bytes()
    try:
        for extra in ((), ("--fix",)):
            code, report = _doctor(orphaned, *extra)
            assert code == 1 and reason in report["error"] and not report["repaired"]
    finally:
        release.set()
        if holder is not None:
            holder.join(30)
    assert orphaned.ledger.read_bytes() == before and not _repair_files(orphaned)
    assert lock.exists() and sidecar.is_dir()


def test_orphaned_owner_repair_refuses_unenumerable_sidecar(orphaned: SimpleNamespace) -> None:
    import os
    import sys

    if sys.platform == "win32" or os.geteuid() == 0:
        pytest.skip("POSIX permission denial required")
    hidden = orphaned.parent.with_suffix("") / "handoff"
    hidden.mkdir(parents=True)
    hidden.chmod(0)
    try:
        code, report = _doctor(orphaned)
    finally:
        hidden.chmod(0o700)
    assert code == 1 and "(retired-parent/)" in report["error"]


def _write_creation_journal(fixture: SimpleNamespace, facts: dict[str, Any]) -> None:
    import sqlite3

    connection = sqlite3.connect(fixture.ledger.parent.parent / "workspace-creation.sqlite3")
    try:
        connection.execute(
            "CREATE TABLE creations(key_digest TEXT,version INTEGER,facts TEXT,status TEXT,worktree TEXT)"
        )
        connection.execute("INSERT INTO creations VALUES(?,?,?,?,?)", (
            "original-key", 1, json.dumps(facts), "terminal", json.dumps({
                "worktree": {"id": fixture.checkout.name, "creation_nonce": "backfilled-nonce"},
            }),
        ))
        connection.commit()
    finally:
        connection.close()


@pytest.mark.parametrize("journal", ["absent", "ordinary-row"])
def test_orphaned_owner_repair_classifies_nonce_bearing_child_without_parent(
    orphaned: SimpleNamespace, journal: str,
) -> None:
    orphaned.data["creation_nonce"] = "backfilled-nonce"
    orphaned.ledger.write_text(yaml.safe_dump(orphaned.data), encoding="utf-8")
    if journal == "ordinary-row":
        _write_creation_journal(orphaned, {})
    code, report = _doctor(orphaned)
    assert (code, report["error"], report["repairable"]) == (0, None, True)
    code, report = _doctor(orphaned, "--fix")
    assert (code, report["repaired"]) == (0, True)
    assert _run(orphaned, recover_retired_owner=None) == 0


def test_orphaned_owner_repair_refuses_journal_receiving_custody(orphaned: SimpleNamespace) -> None:
    orphaned.data["creation_nonce"] = "backfilled-nonce"
    orphaned.ledger.write_text(yaml.safe_dump(orphaned.data), encoding="utf-8")
    _write_creation_journal(orphaned, {"receiving_allocation": {"origin": orphaned.data["owner_ref"]}})
    before = orphaned.ledger.read_bytes()
    for extra in ((), ("--fix",)):
        code, report = _doctor(orphaned, *extra)
        assert code == 1 and "receiving allocation metadata" in report["error"]
    assert orphaned.ledger.read_bytes() == before and not _repair_files(orphaned)


@pytest.mark.parametrize("journal", ["unfinished", "invalid"])
def test_orphaned_owner_repair_refuses_unsettled_child_relocation(
    orphaned: SimpleNamespace, journal: str,
) -> None:
    from agent_worktrees import checkout_relocation_state

    name = orphaned.checkout.name
    target = orphaned.checkout.resolve().parent / "moved"
    data: dict[str, Any] = {"schema": "unsupported"} if journal == "invalid" else {
        "schema": "agent-worktrees.checkout-relocation.v1", "phase": "copying",
        "identity": {"worktree_id": name}, "source": str(orphaned.checkout.resolve()),
        "destination": str(target / name), "stage": str(target / f"{name}.relocating-{'0' * 16}"),
        "fingerprint": "a" * 64, "permissions": {"trust": None, "permissions": None},
        "head": "b" * 40, "ledger_sha256": "c" * 64,
    }
    checkout_relocation_state.write(orphaned.ledger, data)
    before = orphaned.ledger.read_bytes()
    for extra in ((), ("--fix",)):
        code, report = _doctor(orphaned, *extra)
        assert code == 1 and "child checkout relocation is not settled" in report["error"]
    assert orphaned.ledger.read_bytes() == before and not _repair_files(orphaned)


@pytest.mark.parametrize("race", ["parent-created", "parent-lock-held"])
def test_orphaned_owner_repair_holds_parent_lock_through_final_proof(
    orphaned: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    from agent_worktrees import orphaned_owner_repair

    prove = orphaned_owner_repair.prove
    calls: list[str] = []

    def contested(record_id: str) -> dict[str, Any]:
        calls.append(record_id)
        if len(calls) == 2 and race == "parent-created":
            orphaned.parent.write_text(yaml.safe_dump(orphaned.parent_data), encoding="utf-8")
        if len(calls) == 2 and race == "parent-lock-held":
            with ThreadPoolExecutor(max_workers=1) as pool:
                probe = pool.submit(
                    lambda: tracking._RecordLock(orphaned.parent, timeout=0, blocking=False)
                    .__enter__().acquired,
                ).result()
            assert probe is False
        return prove(record_id)

    monkeypatch.setattr(orphaned_owner_repair, "prove", contested)
    before = orphaned.ledger.read_bytes()
    code, report = _doctor(orphaned, "--fix")
    assert len(calls) == 2
    if race == "parent-created":
        assert code == 1 and "parent tracking state is still present" in report["error"]
        assert orphaned.ledger.read_bytes() == before and not _repair_files(orphaned)
    else:
        assert (code, report["repaired"]) == (0, True)


@pytest.mark.parametrize("controller", ["owner", "foreign", "anonymous-session"])
def test_orphaned_owner_repair_checks_active_controller_relations(
    orphaned: SimpleNamespace, controller: str,
) -> None:
    relation: dict[str, Any] = {
        "kind": "worktree", "source": "owner-ref", "state": "active",
        "relation_revision": 1, "created_at": "2026-01-01T00:00:00+00:00",
        "controller_ref": {
            "owner": orphaned.data["owner_ref"],
            "foreign": f"{orphaned.local_machine}/example/other-parent",
        }.get(controller),
    }
    if controller == "anonymous-session":
        relation.update(kind="session", source="parent-session", controller_session_id="session-1")
        del relation["controller_ref"]
    orphaned.data.update(controllers=[relation], controller_revision=1)
    orphaned.ledger.write_text(yaml.safe_dump(orphaned.data), encoding="utf-8")
    assert not tracking.load_record(orphaned.ledger).controller_metadata_opaque
    code, report = _doctor(orphaned)
    if controller == "owner":
        assert (code, report["error"], report["repairable"]) == (0, None, True)
    else:
        assert code == 1 and "active controller relation" in report["error"]


@pytest.mark.parametrize("audit", ["matching", "mismatched"])
def test_orphaned_owner_repair_retry_accepts_only_matching_audit(
    orphaned: SimpleNamespace, audit: str,
) -> None:
    import hashlib

    before = orphaned.ledger.read_bytes()
    stem = f"{orphaned.ledger.name}.orphaned-owner-{hashlib.sha256(before).hexdigest()[:16]}"
    (orphaned.ledger.parent / f"{stem}.bak").write_bytes(before)
    (orphaned.ledger.parent / f"{stem}.json").write_text(json.dumps({
        "version": 1, "action": "remove-orphaned-owner-ref",
        "worktree_id": orphaned.checkout.name if audit == "matching" else "another-child",
        "backup": f"{stem}.bak", "repaired_at": "2000-01-01T00:00:00+00:00",
    }), encoding="utf-8")
    code, report = _doctor(orphaned, "--fix")
    if audit == "matching":
        assert (code, report["repaired"]) == (0, True)
        assert tracking.load_record(orphaned.ledger).owner_ref is None
    else:
        assert code == 1 and "cannot be verified" in report["error"]
        assert orphaned.ledger.read_bytes() == before


@pytest.mark.parametrize("with_session", [False, True])
def test_orphaned_owner_repair_unblocks_finalized_child_cleanup(
    orphaned: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, with_session: bool,
) -> None:
    from agent_worktrees import cleanup_gc_cli, cleanup_reap, procs

    session_id = "af48e0c0-87ef-43fb-a96e-a6aa1c01aa06"
    base_ref = f"{orphaned.local_machine}/example/retired-parent"
    owner_ref = f"{base_ref}#{session_id}" if with_session else base_ref
    orphaned.data.update(
        status="finalized",
        completed_at="2026-11-10T10:00:00",
        resources=[],
        owner_ref=owner_ref,
        controllers=[{
            "kind": "worktree",
            "source": "owner-ref",
            "state": "active",
            "relation_revision": 1,
            "created_at": "2026-11-06T12:00:00+00:00",
            "controller_ref": owner_ref,
            **({"controller_session_id": session_id} if with_session else {}),
        }],
        controller_revision=1,
    )
    orphaned.ledger.write_text(yaml.safe_dump(orphaned.data), encoding="utf-8")
    # Leave the empty unheld .lock sidecar that ordinary parent record pruning leaves behind.
    orphaned.parent.with_suffix(".lock").write_bytes(b"")

    monkeypatch.setattr(sessions, "verify_worktree_active", lambda record, **kw: sessions.LiveVerdict())
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda records: sessions.SessionContext())
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda path: None)

    config = orphaned.load()
    before_cleanup = cleanup_gc_cli._revalidate_cleanup_safety(
        orphaned.checkout.name,
        repo=config.default_repo,
        tracking_path=orphaned.ledger.parent,
    )
    assert not before_cleanup.cleanable
    assert "doctor --repair-orphaned-owner" in before_cleanup.reason
    if with_session:
        assert "--recover-retired-owner" not in before_cleanup.reason

    code, report = _doctor(orphaned)
    assert (code, report["error"], report["repairable"], report["repaired"]) == (0, None, True, False)
    assert report["evidence"]["owner_ref"] == owner_ref
    if with_session:
        assert report["evidence"]["owner_session"] == f"dead ({session_id})"
    else:
        assert "owner_session" not in report["evidence"]
    assert report["evidence"]["residual_parent_artifacts"] == ["retired-parent.lock (empty, unheld)"]

    code, report = _doctor(orphaned, "--fix")
    assert (code, report["repaired"]) == (0, True)
    repaired = tracking.load_record(orphaned.ledger)
    assert repaired.owner_ref is None and repaired.status == "finalized"

    after_cleanup = cleanup_gc_cli._revalidate_cleanup_safety(
        orphaned.checkout.name,
        repo=config.default_repo,
        tracking_path=orphaned.ledger.parent,
        reap=lambda rec, info: cleanup_reap._reap_locked(
            rec, info, config.default_repo, orphaned.ledger.parent,
        ),
    )
    assert after_cleanup.cleanable and after_cleanup.failures == 0, (
        after_cleanup.reason, after_cleanup.warnings,
    )
    assert not orphaned.checkout.exists()
    retired = tracking.load_record(orphaned.ledger)
    assert retired.status == "archived" and retired.reaped_at


@pytest.mark.parametrize(("fault", "reason"), [
    ("live-owner-session", "controlling parent session is still live"),
    ("unknown-owner-session", "cannot be proven inactive"),
    ("traversal-owner-session", "ordinary qualified worktree owner"),
    ("anchor-owner-session", "ordinary qualified worktree owner"),
    ("live-controller-ref-session", "controlling parent session is still live"),
    ("traversal-controller-ref-session", "child controller metadata is opaque"),
])
def test_orphaned_owner_repair_refuses_unproven_or_invalid_session_qualified_owner(
    orphaned: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, fault: str, reason: str,
) -> None:
    session_id = "af48e0c0-87ef-43fb-a96e-a6aa1c01aa06"
    if fault == "traversal-owner-session":
        orphaned.data["owner_ref"] = f"{orphaned.local_machine}/example/retired-parent#../escape"
    elif fault == "anchor-owner-session":
        orphaned.data["owner_ref"] = f"{orphaned.local_machine}/example/@anchor#{session_id}"
    elif fault in {"live-owner-session", "unknown-owner-session"}:
        orphaned.data["owner_ref"] = f"{orphaned.local_machine}/example/retired-parent#{session_id}"
        state = "live" if fault == "live-owner-session" else "unknown"
        monkeypatch.setattr(session_liveness, "session_liveness", lambda sid: state)
    else:
        other_sid = "../escape" if fault == "traversal-controller-ref-session" else "22222222-3333-4444-8555-666666666666"
        orphaned.data.update(
            controllers=[{
                "kind": "worktree",
                "source": "owner-ref",
                "state": "active",
                "relation_revision": 1,
                "created_at": "2026-11-06T12:00:00+00:00",
                "controller_ref": f"{orphaned.local_machine}/example/retired-parent#{other_sid}",
            }],
            controller_revision=1,
        )
        if fault == "live-controller-ref-session":
            monkeypatch.setattr(
                session_liveness,
                "session_liveness",
                lambda sid: "live" if sid == other_sid else "dead",
            )
    orphaned.ledger.write_text(yaml.safe_dump(orphaned.data), encoding="utf-8")
    before = orphaned.ledger.read_bytes()
    for extra in ((), ("--fix",)):
        code, report = _doctor(orphaned, *extra)
        assert code == 1 and reason in report["error"] and not report["repaired"]
    assert orphaned.ledger.read_bytes() == before and not _repair_files(orphaned)


def test_orphaned_owner_repair_tolerates_non_live_parent_sidecar_residue(
    orphaned: SimpleNamespace,
) -> None:
    sidecar = orphaned.parent.with_suffix("")
    (sidecar / "hook-facts").mkdir(parents=True)
    (sidecar / "handoff").mkdir(parents=True)
    (sidecar / "launch-admission.lock").write_text("999999              ", encoding="ascii")
    (sidecar / "lifecycle.lock").write_text("999999              ", encoding="ascii")
    (sidecar / "dehydration-candidate.lock").write_bytes(b"")
    (sidecar / "launch-seed.json").write_text(
        json.dumps({"version": 1, "seed_id": "seed-1", "finished": True}), encoding="utf-8",
    )
    (sidecar / "hook-facts" / "00a1694129b84127a9326bcef5199f15.json").write_text(
        json.dumps({"ok": True}), encoding="utf-8",
    )
    (sidecar / "handoff" / "handoff-e2c0dbfb-6b7d-44ec-bec4-8d13ac8019b6.json").write_text(
        json.dumps({"consumed": True}), encoding="utf-8",
    )

    code, report = _doctor(orphaned)
    assert (code, report["error"], report["repairable"]) == (0, None, True)
    artifacts = report["evidence"]["residual_parent_artifacts"]
    assert any("non-live residue:" in item for item in artifacts)

    code, report = _doctor(orphaned, "--fix")
    assert (code, report["repaired"]) == (0, True)
    assert (sidecar / "launch-admission.lock").read_text(encoding="ascii") == "999999              "
    assert (sidecar / "handoff" / "handoff-e2c0dbfb-6b7d-44ec-bec4-8d13ac8019b6.json").is_file()


@pytest.mark.parametrize("fault", [
    "held-launch-admission-lock",
    "unconsumed-handoff",
    "unfinished-launch-seed",
    "unknown-hook-fact-name",
])
def test_orphaned_owner_repair_refuses_active_or_unrecognized_sidecar_residue(
    orphaned: SimpleNamespace, fault: str,
) -> None:
    import threading
    from single_instance_lease import SingleInstance

    sidecar = orphaned.parent.with_suffix("")
    (sidecar / "handoff").mkdir(parents=True)
    (sidecar / "hook-facts").mkdir(parents=True)
    release, ready, holder = threading.Event(), threading.Event(), None
    if fault == "held-launch-admission-lock":
        def hold() -> None:
            with SingleInstance(sidecar, service="worktree launch admission", lock_name="launch-admission.lock"):
                ready.set()
                release.wait(30)

        holder = threading.Thread(target=hold)
        holder.start()
        assert ready.wait(30)
        expected = "launch-admission.lock is currently held"
    elif fault == "unconsumed-handoff":
        (sidecar / "handoff" / "handoff-pending-1234.json").write_text(
            json.dumps({"consumed": False}), encoding="utf-8",
        )
        expected = "(retired-parent/)"
    elif fault == "unfinished-launch-seed":
        (sidecar / "launch-seed.json").write_text(
            json.dumps({"version": 1, "seed_id": "seed-1", "finished": False}), encoding="utf-8",
        )
        expected = "(retired-parent/)"
    else:
        (sidecar / "hook-facts" / "notes.txt").write_text("keep", encoding="utf-8")
        expected = "(retired-parent/)"
    before = orphaned.ledger.read_bytes()
    try:
        for extra in ((), ("--fix",)):
            code, report = _doctor(orphaned, *extra)
            assert code == 1 and expected in report["error"] and not report["repaired"]
    finally:
        release.set()
        if holder is not None:
            holder.join(30)
    assert orphaned.ledger.read_bytes() == before and not _repair_files(orphaned)


def test_orphaned_owner_repair_allows_paired_harness_external_owner_but_refuses_knowledge_companion(
    orphaned: SimpleNamespace,
) -> None:
    orphaned.data.update(
        pair_id="pair-001",
        pair_role="harness",
        pair_kind="worktree",
        pair_ref=f"{orphaned.local_machine}/knowledge/old-host-worktree-k",
    )
    orphaned.ledger.write_text(yaml.safe_dump(orphaned.data, sort_keys=False), encoding="utf-8")
    code, report = _doctor(orphaned, "--fix")
    assert (code, report["error"], report["repaired"]) == (0, None, True)
    repaired = tracking.load_record(orphaned.ledger)
    assert repaired.owner_ref is None
    assert repaired.pair_id == "pair-001"
    assert repaired.pair_role == "harness"
    assert repaired.pair_ref == f"{orphaned.local_machine}/knowledge/old-host-worktree-k"

    orphaned.data.update(
        pair_role="knowledge",
        pair_ref=orphaned.data["owner_ref"],
    )
    orphaned.ledger.write_text(yaml.safe_dump(orphaned.data, sort_keys=False), encoding="utf-8")
    code, report = _doctor(orphaned)
    assert code == 1 and "paired records keep their reciprocal relation" in report["error"]


def test_orphaned_owner_repair_tolerates_bind_nudge_history_and_aborted_handoff(
    orphaned: SimpleNamespace,
) -> None:
    parent_dir = orphaned.parent.parent
    parent_id = orphaned.parent.stem
    (parent_dir / f"{parent_id}.bind-nudge-at").write_text("1731628800.5", encoding="utf-8")
    (parent_dir / f"{parent_id}.history.jsonl").write_text(
        json.dumps(
            {"at": "2026-11-04T21:52:32", "changed": ["title"], "title": "line1\u2028line2\u2029next"},
            ensure_ascii=False,
        ) + "\n",
        encoding="utf-8",
    )
    (parent_dir / f"{parent_id}.pr-authority.lock").write_bytes(b"")
    sidecar = orphaned.parent.with_suffix("")
    (sidecar / "handoff").mkdir(parents=True)
    (sidecar / "handoff" / "handoff-aborted-01.json").write_text(
        json.dumps({"consumed": False, "aborted": True}), encoding="utf-8",
    )

    code, report = _doctor(orphaned)
    assert (code, report["error"], report["repairable"]) == (0, None, True)
    artifacts = report["evidence"]["residual_parent_artifacts"]
    assert f"{parent_id}.bind-nudge-at (nudge cooldown)" in artifacts
    assert f"{parent_id}.history.jsonl (disposition history)" in artifacts
    assert f"{parent_id}.pr-authority.lock (empty, unheld)" in artifacts

    code, report = _doctor(orphaned, "--fix")
    assert (code, report["repaired"]) == (0, True)


@pytest.mark.parametrize(("fault", "expected"), [
    ("yaml-beats-sidecars", "parent tracking state is still present (retired-parent.yaml)"),
    ("bad-bind-nudge", "parent tracking state is still present (retired-parent.bind-nudge-at)"),
    ("bad-history", "parent tracking state is still present (retired-parent.history.jsonl)"),
])
def test_orphaned_owner_repair_reports_yaml_first_and_refuses_corrupt_sidecars(
    orphaned: SimpleNamespace, fault: str, expected: str,
) -> None:
    parent_dir = orphaned.parent.parent
    parent_id = orphaned.parent.stem
    if fault == "yaml-beats-sidecars":
        (parent_dir / f"{parent_id}.bind-nudge-at").write_text("not-a-timestamp", encoding="utf-8")
        (parent_dir / f"{parent_id}.history.jsonl").write_text("not-json\n", encoding="utf-8")
        orphaned.parent.write_text(yaml.safe_dump(orphaned.parent_data), encoding="utf-8")
    elif fault == "bad-bind-nudge":
        (parent_dir / f"{parent_id}.bind-nudge-at").write_text("unexpected-text", encoding="utf-8")
    else:
        (parent_dir / f"{parent_id}.history.jsonl").write_text("{broken json\n", encoding="utf-8")

    code, report = _doctor(orphaned)
    assert code == 1 and expected in report["error"] and not report["repaired"]

