"""Tests for #16634: partial-skip claims sweep, bounded lease/task probes, and pruned-child safety."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from machine_transport import LocalExecutionContext

from agent_worktrees import (
    activity,
    claim_history,
    claim_providers,
    claims_cli,
    claims_sweep_cli,
    config as cfg,
    execution_spaces,
    finalize,
    git_ops,
    lease_config,
    lease_store,
    obligations,
    record_reporting,
    sweep,
    sweep_lease,
    task_claim_registry,
    tracking,
)


def _setup_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    machine: str = "worker-a",
    project: str = "demo",
) -> tuple[Path, cfg.Config]:
    tdir = tmp_path / f".{project}" / "worktrees"
    tdir.mkdir(parents=True, exist_ok=True)
    platform = cfg.detect_platform()
    reporter = LocalExecutionContext(machine, machine, platform, machine, None)
    monkeypatch.setattr(record_reporting, "local_context", lambda *_a, **_k: reporter)
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / f".{name or project}")
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tdir)
    conf = cfg.Config(
        srcroot=str(tmp_path),
        machine=machine,
        platform=platform,
        repo_name=project,
        repos={
            project: cfg.RepoConfig(
                anchor=str(tmp_path),
                worktree_root=str(tmp_path / f".{project}"),
            ),
        },
    )
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: conf)
    return tdir, conf


def _git_no_branch_clean_worktrees(*args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    """Fake git where no child branch exists and `worktree list` reports no active child checkout."""
    if args[:2] == ("worktree", "list"):
        return subprocess.CompletedProcess(list(args), 0, "", "")
    return subprocess.CompletedProcess(list(args), 1, "", "")


def _make_record(
    tdir: Path,
    worktree_id: str,
    *,
    project: str = "demo",
    machine: str = "worker-a",
    platform: str | None = None,
    owner_ref: str | None = None,
    resources: list[tracking.ResourceClaim] | None = None,
) -> tracking.WorktreeRecord:
    plat = platform or cfg.detect_platform()
    rec = tracking.create_new_record(
        worktree_id,
        f"worktree/{worktree_id}",
        str(tdir.parent / worktree_id),
        project,
        machine,
        plat,
        tdir,
    )
    rec.owner_ref = owner_ref
    rec.resources = list(resources or [])
    tracking.save_record(rec, tdir / f"{worktree_id}.yaml")
    return rec


# ── 1. Partial-skip & owned-child settlement in _claims_sweep ────────────────

def test_claims_sweep_apply_continues_past_refused_record_and_reports_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir, _conf = _setup_project(tmp_path, monkeypatch)
    _make_record(
        tdir,
        "wt-a-refused",
        resources=[tracking.ResourceClaim(kind="pr", ref="o/r#1", state="active")],
    )
    _make_record(
        tdir,
        "wt-b-eligible",
        resources=[tracking.ResourceClaim(kind="pr", ref="o/r#2", state="active")],
    )

    def _mutation_gate(rec: tracking.WorktreeRecord, _config: cfg.Config) -> None:
        if rec.worktree_id == "wt-a-refused":
            raise execution_spaces.ExecutionSpaceError(
                "record belongs to a different execution space/platform",
            )

    monkeypatch.setattr(claims_sweep_cli, "require_record_mutation", _mutation_gate)
    monkeypatch.setattr(
        sweep, "make_resolvers",
        lambda _cfg: (lambda _c: True, lambda _c: True),
    )
    logged: list[dict[str, Any]] = []
    monkeypatch.setattr(activity, "log_event", lambda name, **kw: logged.append({"name": name, **kw}))

    rc = claims_cli._claims_sweep(argparse.Namespace(apply=True, json=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["applied"] is True
    assert out["count"] == 1
    assert out["reclaimed"] == [{"owner": "wt-b-eligible", "kind": "pr", "ref": "o/r#2"}]
    assert out["skipped_count"] == 1
    assert out["skipped"][0]["worktree_id"] == "wt-a-refused"
    assert "different execution space" in out["skipped"][0]["reason"]

    # Refused record stayed untouched; eligible record settled on disk.
    refused = tracking.load_record(tdir / "wt-a-refused.yaml")
    eligible = tracking.load_record(tdir / "wt-b-eligible.yaml")
    assert refused.resources[0].state == "active"
    assert eligible.resources[0].state == "released"
    assert len(logged) == 1 and logged[0]["worktree_id"] == "wt-b-eligible"


def test_claims_sweep_apply_settles_pr_and_session_on_owned_child_sparing_other_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir, _conf = _setup_project(tmp_path, monkeypatch)
    _make_record(
        tdir,
        "wt-child",
        owner_ref="worker-a/parent-proj/wt-parent",
        resources=[
            tracking.ResourceClaim(kind="pr", ref="o/r#10", state="active"),
            tracking.ResourceClaim(
                kind="session", ref="worker-a/demo/wt-child#dead-sess", state="active",
            ),
            tracking.ResourceClaim(
                kind="worktree", ref="worker-a/demo/wt-grandchild", state="active",
            ),
        ],
    )
    _make_record(
        tdir,
        "wt-peer",
        resources=[tracking.ResourceClaim(kind="pr", ref="o/r#11", state="active")],
    )

    def _mutation_gate(rec: tracking.WorktreeRecord, _config: cfg.Config) -> None:
        if rec.worktree_id == "wt-child":
            raise execution_spaces.OwnedChildParentUnprovenError(
                "owned local record requires its original receiving allocation or proven local parent",
            )

    monkeypatch.setattr(claims_sweep_cli, "require_record_mutation", _mutation_gate)
    monkeypatch.setattr(
        sweep, "make_resolvers",
        lambda _cfg: (lambda _c: True, lambda _c: True),
    )

    rc = claims_cli._claims_sweep(argparse.Namespace(apply=True, json=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["count"] == 3
    reclaimed_pairs = {(r["owner"], r["kind"], r["ref"]) for r in out["reclaimed"]}
    assert reclaimed_pairs == {
        ("wt-child", "pr", "o/r#10"),
        ("wt-child", "session", "worker-a/demo/wt-child#dead-sess"),
        ("wt-peer", "pr", "o/r#11"),
    }
    # Non-PR/non-session worktree claim on the unproven child was spared and surfaced in skipped.
    assert out["skipped_count"] == 1
    assert out["skipped"][0]["worktree_id"] == "wt-child"

    child = tracking.load_record(tdir / "wt-child.yaml")
    by_kind = {c.kind: c.state for c in child.resources}
    assert by_kind["pr"] == obligations.RELEASED
    assert by_kind["session"] == obligations.ABANDONED
    assert by_kind["worktree"] == obligations.ACTIVE

    peer = tracking.load_record(tdir / "wt-peer.yaml")
    assert peer.resources[0].state == obligations.RELEASED


def test_claims_sweep_apply_owned_child_with_only_pr_and_session_has_no_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir, _conf = _setup_project(tmp_path, monkeypatch)
    _make_record(
        tdir,
        "wt-child",
        owner_ref="worker-a/parent-proj/wt-parent",
        resources=[tracking.ResourceClaim(kind="pr", ref="o/r#22", state="active")],
    )

    def _mutation_gate(rec: tracking.WorktreeRecord, _config: cfg.Config) -> None:
        raise execution_spaces.OwnedChildParentUnprovenError(
            "owned local record requires its original receiving allocation or proven local parent",
        )

    monkeypatch.setattr(claims_sweep_cli, "require_record_mutation", _mutation_gate)
    monkeypatch.setattr(
        sweep, "make_resolvers",
        lambda _cfg: (lambda _c: True, lambda _c: True),
    )

    rc = claims_cli._claims_sweep(argparse.Namespace(apply=True, json=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["count"] == 1
    assert out["skipped"] == [] and out["skipped_count"] == 0


def test_claims_sweep_apply_all_records_refused_returns_nonzero_with_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir, _conf = _setup_project(tmp_path, monkeypatch)
    _make_record(
        tdir,
        "wt-foreign",
        resources=[tracking.ResourceClaim(kind="pr", ref="o/r#1", state="active")],
    )

    def _refuse(_rec: tracking.WorktreeRecord, _config: cfg.Config) -> None:
        raise execution_spaces.ExecutionSpaceError(
            "record belongs to a different execution space/platform",
        )

    monkeypatch.setattr(claims_sweep_cli, "require_record_mutation", _refuse)
    monkeypatch.setattr(
        sweep, "make_resolvers",
        lambda _cfg: (lambda _c: True, lambda _c: True),
    )
    rc = claims_cli._claims_sweep(argparse.Namespace(apply=True, json=True))
    assert rc == 1
    out = json.loads(capfd.readouterr().out)
    assert out["count"] == 0 and out["skipped_count"] == 1
    assert "different execution space" in out["error"]


# ── 2. Bounded/cached lease inspection & conservative terminal task checks ───

def test_lease_session_caches_unconfigured_and_short_circuits_unreachable_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_calls = 0

    def _unconfigured() -> Any:
        nonlocal settings_calls
        settings_calls += 1
        raise lease_config.ConfigError("no lease store configured")

    monkeypatch.setattr(lease_config, "load_lease_settings", _unconfigured)
    session = sweep_lease.LeaseSweepSession(None)
    for idx in range(20):
        assert session.lease_disposition("container", f"ctr-{idx}") is None
    assert settings_calls == 1

    # Unreachable origin short-circuits after first GitError across remaining claims.
    inspect_calls = 0
    fake_settings = lease_config.LeaseSettings(origin="https://unreachable.example.test/store.git")
    monkeypatch.setattr(task_claim_registry, "load_task_claim_settings", lambda: fake_settings)

    class _FailingStore:
        def __init__(self, _settings: Any) -> None:
            pass

        def inspect(self, _kind: str, _ref: str) -> Any:
            nonlocal inspect_calls
            inspect_calls += 1
            raise lease_store.GitError("network timeout")

    monkeypatch.setattr(lease_store, "GitLeaseStore", _FailingStore)
    session2 = sweep_lease.LeaseSweepSession(None)
    for idx in range(30):
        assert session2.lease_disposition("task", f"legacy-{idx}") is None
    assert inspect_calls == 1


def test_lease_session_prefetches_remote_refs_once_for_real_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_settings = lease_config.LeaseSettings(origin="https://store.example.test/leases.git")
    monkeypatch.setattr(task_claim_registry, "load_task_claim_settings", lambda: fake_settings)
    prefetch_calls = 0
    inspect_calls = 0

    def _fake_prefetch(
        origin: str, ref_prefix: str, **_kwargs: Any,
    ) -> set[str]:
        nonlocal prefetch_calls
        prefetch_calls += 1
        return set()  # no lease refs exist on remote

    def _fail_inspect(self: lease_store.GitLeaseStore, _kind: str, _ref: str) -> Any:
        nonlocal inspect_calls
        inspect_calls += 1
        raise AssertionError("inspect should not be called when ref is absent from prefetch")

    monkeypatch.setattr(sweep_lease, "_prefetch_remote_lease_refs", _fake_prefetch)
    monkeypatch.setattr(lease_store.GitLeaseStore, "inspect", _fail_inspect)

    session = sweep_lease.LeaseSweepSession(None)
    for idx in range(40):
        assert session.lease_disposition("task", f"legacy-task-{idx}") is None
    assert prefetch_calls == 1
    assert inspect_calls == 0


def test_lease_session_per_claim_protocol_error_does_not_poison_healthy_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_settings = lease_config.LeaseSettings(origin="https://store.example.test/leases.git")
    monkeypatch.setattr(task_claim_registry, "load_task_claim_settings", lambda: fake_settings)
    settled_snap = SimpleNamespace(record=SimpleNamespace(context={"disposition": "released"}))

    class _MixedStore:
        def __init__(self, _settings: Any) -> None:
            pass

        def inspect(self, _kind: str, ref: str) -> Any:
            if ref == "bad:ref":
                raise ValueError("invalid lease key")
            if ref == "good-ref":
                return settled_snap
            return None

    monkeypatch.setattr(lease_store, "GitLeaseStore", _MixedStore)
    session = sweep_lease.LeaseSweepSession(None)
    assert session.lease_disposition("task", "bad:ref") is None
    assert session.lease_disposition("task", "good-ref") == obligations.RELEASED


def test_task_provider_terminal_settles_only_confirmed_completed_or_abandoned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uuid_done = "550e8400-e29b-41d4-a716-446655440001"
    uuid_abandoned = "550e8400-e29b-41d4-a716-446655440002"
    uuid_active = "550e8400-e29b-41d4-a716-446655440003"
    uuid_queued = "550e8400-e29b-41d4-a716-446655440004"
    uuid_missing = "550e8400-e29b-41d4-a716-446655440005"

    responses: dict[str, dict[str, Any]] = {
        f"dispatch-local-task:{uuid_done}": {"available": True, "exists": True, "state": "completed"},
        f"dispatch-central-task:{uuid_done}": {"available": True, "exists": False},
        f"dispatch-local-task:{uuid_abandoned}": {"available": True, "exists": True, "state": "abandoned"},
        f"dispatch-central-task:{uuid_abandoned}": {"available": True, "exists": False},
        f"dispatch-local-task:{uuid_active}": {"available": True, "exists": True, "state": "started"},
        f"dispatch-central-task:{uuid_active}": {"available": True, "exists": False},
        f"dispatch-local-task:{uuid_queued}": {"available": True, "exists": True, "state": "queued"},
        f"dispatch-central-task:{uuid_queued}": {"available": True, "exists": False},
        f"dispatch-local-task:{uuid_missing}": {"available": True, "exists": False},
        f"dispatch-central-task:{uuid_missing}": {"available": True, "exists": False},
        "dispatch-local-task:t-done": {"available": True, "exists": True, "state": "completed"},
        "dispatch-central-task:t-running": {"available": True, "exists": True, "state": "claimed"},
    }
    monkeypatch.setattr(
        claim_providers, "discover_claim_providers",
        lambda *_a, **_k: (
            {
                "dispatch-task": object(),
                "dispatch-local-task": object(),
                "dispatch-central-task": object(),
            },
            [],
        ),
    )
    monkeypatch.setattr(
        claim_providers, "resolve_claim_status",
        lambda ref, **_k: responses.get(ref, {"available": False, "reason": "unknown"}),
    )

    session = sweep_lease.LeaseSweepSession(None)
    assert session.task_provider_terminal(uuid_done) is True
    assert session.task_provider_terminal(uuid_abandoned) is True
    assert session.task_provider_terminal("dispatch-local-task:t-done") is True
    # Active, queued, 404/absent, non-UUID legacy watcher refs -> spared (None).
    assert session.task_provider_terminal(uuid_active) is None
    assert session.task_provider_terminal(uuid_queued) is None
    assert session.task_provider_terminal(uuid_missing) is None
    assert session.task_provider_terminal("dispatch-central-task:t-running") is None
    assert session.task_provider_terminal("deadbeef:42") is None


def test_task_provider_terminal_spares_conflicting_explicit_authorities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uuid_conflict = "550e8400-e29b-41d4-a716-446655440099"
    responses: dict[str, dict[str, Any]] = {
        f"dispatch-task:{uuid_conflict}": {
            "available": False, "reason": "explicit authority required",
        },
        f"dispatch-local-task:{uuid_conflict}": {
            "available": True, "exists": True, "state": "completed",
        },
        f"dispatch-central-task:{uuid_conflict}": {
            "available": True, "exists": True, "state": "queued",
        },
    }
    monkeypatch.setattr(
        claim_providers, "discover_claim_providers",
        lambda *_a, **_k: (
            {
                "dispatch-task": object(),
                "dispatch-local-task": object(),
                "dispatch-central-task": object(),
            },
            [],
        ),
    )
    monkeypatch.setattr(
        claim_providers, "resolve_claim_status",
        lambda ref, **_k: responses[ref],
    )
    session = sweep_lease.LeaseSweepSession(None)
    assert session.task_provider_terminal(uuid_conflict) is None


def test_task_provider_terminal_requires_both_explicit_authorities_without_unavailable_missing_or_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uuid_1 = "550e8400-e29b-41d4-a716-446655440101"
    uuid_2 = "550e8400-e29b-41d4-a716-446655440102"
    uuid_3 = "550e8400-e29b-41d4-a716-446655440103"
    uuid_4 = "550e8400-e29b-41d4-a716-446655440104"

    all_providers = {
        "dispatch-task": object(),
        "dispatch-local-task": object(),
        "dispatch-central-task": object(),
    }

    # Case A: local=completed, central=absent (404) -> unambiguously terminal.
    responses_ok: dict[str, dict[str, Any]] = {
        f"dispatch-task:{uuid_1}": {"available": False, "reason": "explicit authority required"},
        f"dispatch-local-task:{uuid_1}": {"available": True, "exists": True, "state": "completed"},
        f"dispatch-central-task:{uuid_1}": {"available": True, "exists": False},
    }
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_k: (all_providers, []))
    monkeypatch.setattr(claim_providers, "resolve_claim_status", lambda ref, **_k: responses_ok[ref])
    assert sweep_lease.LeaseSweepSession(None).task_provider_terminal(uuid_1) is True

    # Case B: local=completed, central=unavailable -> MUST stay unresolved (None).
    responses_unavail: dict[str, dict[str, Any]] = {
        f"dispatch-task:{uuid_2}": {"available": False, "reason": "explicit authority required"},
        f"dispatch-local-task:{uuid_2}": {"available": True, "exists": True, "state": "completed"},
        f"dispatch-central-task:{uuid_2}": {"available": False, "reason": "coordinator unreachable"},
    }
    monkeypatch.setattr(claim_providers, "resolve_claim_status", lambda ref, **_k: responses_unavail[ref])
    assert sweep_lease.LeaseSweepSession(None).task_provider_terminal(uuid_2) is None

    # Case C: missing central provider registration -> MUST stay unresolved (None).
    monkeypatch.setattr(
        claim_providers, "discover_claim_providers",
        lambda *_a, **_k: ({"dispatch-task": object(), "dispatch-local-task": object()}, []),
    )
    assert sweep_lease.LeaseSweepSession(None).task_provider_terminal(uuid_3) is None

    # Case D: task budget exhausted -> MUST stay unresolved (None).
    monkeypatch.setattr(claim_providers, "discover_claim_providers", lambda *_a, **_k: (all_providers, []))
    monkeypatch.setattr(
        claim_providers, "resolve_claim_status",
        lambda ref, **_k: {"available": True, "exists": True, "state": "completed"},
    )
    exhausted = sweep_lease.LeaseSweepSession(None, task_budget_seconds=0.0)
    assert exhausted.task_provider_terminal(uuid_4) is None


def test_task_provider_discovery_runs_once_and_passes_cached_providers_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    discover_calls = 0
    fake_manifest = claim_providers.ClaimProviderManifest(
        namespace="dispatch-local-task",
        plugin="agent-dispatch@test",
        plugin_root="/tmp/fake-plugin",
        status_command=("agent-dispatch", "--local"),
        reclaim_command=None,
    )

    def _discover(*_a: Any, **_k: Any) -> tuple[dict[str, claim_providers.ClaimProviderManifest], list[Any]]:
        nonlocal discover_calls
        discover_calls += 1
        return ({"dispatch-local-task": fake_manifest}, [])

    monkeypatch.setattr(claim_providers, "discover_claim_providers", _discover)
    monkeypatch.setattr(
        claim_providers, "_run_callback",
        lambda *_a, **_k: {"exists": True, "state": "completed"},
    )
    session = sweep_lease.LeaseSweepSession(None)
    assert session.task_provider_terminal("dispatch-local-task:t-1") is True
    assert session.task_provider_terminal("dispatch-local-task:t-2") is True
    assert session.task_provider_terminal("dispatch-local-task:t-3") is True
    assert discover_calls == 1


def test_lease_store_inspect_enforces_shared_deadline_inside_git_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    fake_settings = lease_config.LeaseSettings(origin="https://store.example.test/leases.git")
    store = lease_store.GitLeaseStore(fake_settings)
    recorded_timeouts: list[float] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_timeouts.append(float(kwargs["timeout"]))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    # Tight 2s deadline must bound subprocess timeout well below the 45s default.
    assert store.inspect("task", "task-1", deadline=time.monotonic() + 2.0) is None
    assert len(recorded_timeouts) == 1
    assert recorded_timeouts[0] <= 2.5

    # Already-expired deadline fails immediately without spawning git.
    recorded_timeouts.clear()
    with pytest.raises(lease_store.GitError, match="timed out"):
        store.inspect("task", "task-1", deadline=time.monotonic() - 1.0)
    assert recorded_timeouts == []


def test_real_writer_to_reader_child_finalization_and_reactivation_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)
    monkeypatch.setattr(git_ops, "git", _git_no_branch_clean_worktrees)
    child_ref = "worker-a/demo/wt-real-child"
    claim = tracking.ResourceClaim(kind="worktree", ref=child_ref, state="active")

    # Ordinary claim_history.record_event(kind="worktree", ...) stays a no-op
    # (preserving SUPPORTED_KINDS == {"pr"}).
    claim_history.record_event(
        kind="worktree", ref=child_ref, worktree_id="wt-parent",
        machine="worker-a", event="released", project="demo",
    )
    assert not history_file.exists()
    assert sweep.safe_of(claim, conf) is None

    # Real finalization writer persists durable child-finalization proof.
    claim_history.record_worktree_finalized(
        child_ref, worktree_id="wt-real-child", machine="worker-a", project="demo",
    )
    assert history_file.exists()
    assert sweep.safe_of(claim, conf) is True

    # Reactivating / re-creating the same worktree ID invalidates old finalization proof.
    tracking.create_new_record(
        "wt-real-child", "worktree/wt-real-child", str(tdir.parent / "wt-real-child"),
        "demo", "worker-a", cfg.detect_platform(), tdir,
    )
    # Remove the YAML to simulate an unfinalized disappearance after reactivation.
    (tdir / "wt-real-child.yaml").unlink()
    assert sweep.safe_of(claim, conf) is None


def test_failed_invalidation_write_blocks_recreation_and_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import tracking_claims

    tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)
    child_ref = "worker-a/demo/wt-unwritable"
    claim_history.record_worktree_finalized(
        child_ref, worktree_id="wt-unwritable", machine="worker-a", project="demo",
    )

    def _boom(**_kwargs: Any) -> None:
        raise OSError("disk read-only")

    monkeypatch.setattr(claim_history, "_append_entry", _boom)
    with pytest.raises(OSError, match="read-only"):
        tracking.create_new_record(
            "wt-unwritable", "worktree/wt-unwritable", str(tdir.parent / "wt-unwritable"),
            "demo", "worker-a", cfg.detect_platform(), tdir,
        )
    assert not (tdir / "wt-unwritable.yaml").exists()

    # Reopening a finalized record also fails closed when invalidation cannot persist.
    rec = tracking.WorktreeRecord(
        worktree_id="wt-unwritable", branch="worktree/wt-unwritable",
        worktree_path=str(tdir.parent / "wt-unwritable"), repo="demo",
        machine="worker-a", platform=cfg.detect_platform(),
        started_at="2026-01-01T00:00:00", last_resumed_at="2026-01-01T00:00:00",
        resume_count=0, title=None, status="finalized", completed_at="2026-01-01T01:00:00",
    )
    with pytest.raises(OSError, match="read-only"):
        tracking_claims.reopen_finalized_owner(rec, reason="new claim")
    assert rec.status == "finalized"


def test_reopen_and_create_if_absent_invalidate_finalization_proof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import tracking_claims, tracking_lifecycle

    tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)
    monkeypatch.setattr(git_ops, "git", _git_no_branch_clean_worktrees)

    # Path A: finalize -> reopen_finalized_owner() -> YAML disappears -> NOT safe.
    child_a = "worker-a/demo/wt-reopened"
    claim_history.record_worktree_finalized(
        child_a, worktree_id="wt-reopened", machine="worker-a", project="demo",
    )
    rec = _make_record(tdir, "wt-reopened")
    rec.status = "finalized"
    assert tracking_claims.reopen_finalized_owner(rec, reason="reopened") is True
    (tdir / "wt-reopened.yaml").unlink()
    assert sweep.safe_of(
        tracking.ResourceClaim(kind="worktree", ref=child_a, state="active"), conf,
    ) is None

    # Path B: finalize -> create_new_record_if_absent() -> YAML disappears -> NOT safe.
    child_b = "worker-a/demo/wt-recreated"
    claim_history.record_worktree_finalized(
        child_b, worktree_id="wt-recreated", machine="worker-a", project="demo",
    )
    _rec_b, created = tracking_lifecycle.create_new_record_if_absent(
        "wt-recreated", "worktree/wt-recreated", str(tdir.parent / "wt-recreated"),
        "demo", "worker-a", cfg.detect_platform(), tdir,
    )
    assert created is True
    (tdir / "wt-recreated.yaml").unlink()
    assert sweep.safe_of(
        tracking.ResourceClaim(kind="worktree", ref=child_b, state="active"), conf,
    ) is None


def test_bare_child_ref_matches_qualified_finalization_history_and_batches_ledger_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)
    monkeypatch.setattr(git_ops, "git", _git_no_branch_clean_worktrees)

    # Real writer persists qualified machine/project/worktree_id; bare parent claim matches.
    claim_history.record_worktree_finalized(
        "worker-a/demo/wt-bare", worktree_id="wt-bare", machine="worker-a", project="demo",
    )
    for idx in range(10):
        claim_history.record_worktree_finalized(
            f"worker-a/demo/wt-batch-{idx}",
            worktree_id=f"wt-batch-{idx}", machine="worker-a", project="demo",
        )

    assert sweep.safe_of(
        tracking.ResourceClaim(kind="worktree", ref="wt-bare", state="active"), conf,
    ) is True

    # Single sweep via make_resolvers reads claim-history.jsonl ONCE across 10 pruned children.
    import builtins
    real_open = builtins.open
    history_opens = 0

    def _counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal history_opens
        if Path(str(file)) == history_file:
            history_opens += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _counting_open)
    _gone, safe = sweep.make_resolvers(conf)
    for idx in range(10):
        assert safe(
            tracking.ResourceClaim(kind="worktree", ref=f"wt-batch-{idx}", state="active"),
        ) is True
    assert history_opens == 1


def test_lease_session_reuses_authenticated_store_and_auth_setup_once_per_sweep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_calls = 0
    ls_remote_calls = 0

    def _fake_auth(remote: str, *, cwd: Any) -> list[str]:
        nonlocal auth_calls
        auth_calls += 1
        return ["-c", "http.extraheader=Authorization: synthetic"]

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal ls_remote_calls
        ls_remote_calls += 1
        return subprocess.CompletedProcess(cmd, 0, "", "")

    fake_settings = lease_config.LeaseSettings(
        origin="https://store.example.test/leases.git",
        auth_remote="origin",
        auth_cwd="/tmp/repo",
    )
    monkeypatch.setattr(task_claim_registry, "load_task_claim_settings", lambda: fake_settings)
    monkeypatch.setattr(git_ops, "_auth_config_args", _fake_auth)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    session = sweep_lease.LeaseSweepSession(None)
    for idx in range(20):
        assert session.lease_disposition("task", f"legacy-{idx}") is None
    assert auth_calls == 1
    assert ls_remote_calls == 1

    # Exhausted lease budget must short-circuit before running auth setup or ls-remote.
    auth_calls = 0
    ls_remote_calls = 0
    expired_session = sweep_lease.LeaseSweepSession(None, lease_budget_seconds=0.0)
    assert expired_session.lease_disposition("task", "legacy-expired") is None
    assert auth_calls == 0
    assert ls_remote_calls == 0


def test_history_index_refreshes_on_mid_sweep_invalidation_backwards_clock_and_orphaned_transition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)
    monkeypatch.setattr(git_ops, "git", _git_no_branch_clean_worktrees)

    # Seed substantial unrelated PR history to verify creation/invalidation is O(1)
    # and never opens claim-history.jsonl when no worktree finalization marker exists.
    unrelated = "\n".join(
        json.dumps({
            "ts": "2026-01-01T00:00:00+00:00", "kind": "pr", "ref": f"o/r#{i}",
            "worktree_id": "wt-u", "machine": "worker-a", "event": "claimed",
        })
        for i in range(500)
    ) + "\n"
    history_file.write_text(unrelated, encoding="utf-8")

    import builtins
    real_open = builtins.open
    ledger_reads = 0

    def _counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal ledger_reads
        mode = args[0] if args else kwargs.get("mode", "r")
        if Path(str(file)) == history_file and "r" in str(mode):
            ledger_reads += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _counting_open)
    # Creating a brand-new worktree performs zero reads of claim-history.jsonl.
    tracking.create_new_record(
        "wt-fresh-o1", "worktree/wt-fresh-o1", str(tdir.parent / "wt-fresh-o1"),
        "demo", "worker-a", cfg.detect_platform(), tdir,
    )
    assert ledger_reads == 0

    # 1) Same resolver reused across mid-sweep invalidation refreshes incrementally.
    child_ref = "worker-a/demo/wt-mid-sweep"
    claim_history.record_worktree_finalized(
        child_ref, worktree_id="wt-mid-sweep", machine="worker-a", project="demo",
    )
    _gone, safe = sweep.make_resolvers(conf)
    mid_claim = tracking.ResourceClaim(kind="worktree", ref=child_ref, state="active")
    assert safe(mid_claim) is True

    # Reactivate with a BACKWARD wall-clock timestamp (earlier ts than finalized).
    with real_open(history_file, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({
            "ts": "2020-01-01T00:00:00+00:00",
            "kind": "worktree",
            "ref": child_ref,
            "worktree_id": "wt-mid-sweep",
            "machine": "worker-a",
            "event": "reactivated",
            "note": "reactivated",
        }) + "\n")
    assert safe(mid_claim) is None

    # 2) Transition finalized -> orphaned invalidates the old finalization proof.
    orphan_ref = "worker-a/demo/wt-orphaned-after-fin"
    claim_history.record_worktree_finalized(
        orphan_ref, worktree_id="wt-orphaned-after-fin", machine="worker-a", project="demo",
    )
    orphan_rec = _make_record(tdir, "wt-orphaned-after-fin")
    orphan_rec.status = "finalized"
    tracking.update_status(orphan_rec, "orphaned", save=False)
    (tdir / "wt-orphaned-after-fin.yaml").unlink()
    assert safe(
        tracking.ResourceClaim(kind="worktree", ref=orphan_ref, state="active"),
    ) is None


def test_history_index_handles_partial_append_read_failure_and_blocks_branch_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)
    # Branch containment WOULD return True if consulted; explicit invalidation or
    # unreadable/partial history must block that fallback.
    monkeypatch.setattr(
        git_ops, "git",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, "abc123\n", ""),
    )
    monkeypatch.setattr(
        finalize, "_is_content_on_upstream",
        lambda branch, upstream, *, cwd: True,
    )

    # 1) Partial trailing reactivated line suppresses cached proof and is re-read once complete.
    ref_partial = "worker-a/demo/wt-partial"
    claim_history.record_worktree_finalized(
        ref_partial, worktree_id="wt-partial", machine="worker-a", project="demo",
    )
    _gone, safe = sweep.make_resolvers(conf)
    partial_claim = tracking.ResourceClaim(kind="worktree", ref=ref_partial, state="active")
    assert safe(partial_claim) is True

    reactivated_line = json.dumps({
        "ts": "2026-01-02T00:00:00+00:00",
        "kind": "worktree",
        "ref": ref_partial,
        "worktree_id": "wt-partial",
        "machine": "worker-a",
        "event": "reactivated",
        "note": "reactivated",
    })
    half = len(reactivated_line) // 2
    with open(history_file, "a", encoding="utf-8") as fh:
        fh.write(reactivated_line[:half])
    # Incomplete trailing fragment must suppress stale proof (not advance past it).
    assert safe(partial_claim) is None
    with open(history_file, "a", encoding="utf-8") as fh:
        fh.write(reactivated_line[half:] + "\n")
    # Once completed, the reactivated entry is parsed AND blocks branch-containment fallback.
    assert safe(partial_claim) is None

    # 2) Read failure after caching finalized clears cached proof and replays on recovery.
    ref_readfail = "worker-a/demo/wt-readfail"
    claim_history.record_worktree_finalized(
        ref_readfail, worktree_id="wt-readfail", machine="worker-a", project="demo",
    )
    readfail_claim = tracking.ResourceClaim(kind="worktree", ref=ref_readfail, state="active")
    assert safe(readfail_claim) is True

    # Append reactivated, then simulate transient open() failure on the ledger.
    claim_history.invalidate_worktree_finalized(
        ref_readfail, worktree_id="wt-readfail", machine="worker-a", project="demo",
    )
    real_open = builtins.open
    fail_reads = True

    def _flaky_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if fail_reads and Path(str(file)) == history_file:
            raise OSError("transient read failure")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _flaky_open)
    assert safe(readfail_claim) is None
    # Recovery replays the ledger from offset 0 and observes the reactivated invalidation.
    fail_reads = False
    assert safe(readfail_claim) is None

    # 3) Explicit invalidation blocks branch containment even on a fresh resolver.
    _gone2, safe2 = sweep.make_resolvers(conf)
    assert safe2(readfail_claim) is None

    # 4) Interrupted invalidation append concatenated with a retry produces a
    # malformed combined line; WorktreeHistoryIndex must fail closed (never
    # preserve the older finalized proof).
    ref_corrupt = "worker-a/demo/wt-corrupt-retry"
    corrupt_history = tmp_path / "claim-history-corrupt.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: corrupt_history)
    claim_history.record_worktree_finalized(
        ref_corrupt, worktree_id="wt-corrupt-retry", machine="worker-a", project="demo",
    )
    # Simulate an interrupted append leaving a partial JSON fragment without '\n',
    # followed by a retry appending the reactivated entry onto that same line.
    with open(corrupt_history, "a", encoding="utf-8") as fh:
        fh.write('{"kind": "worktree", "event": "reac')
    claim_history.invalidate_worktree_finalized(
        ref_corrupt, worktree_id="wt-corrupt-retry", machine="worker-a", project="demo",
    )
    _gone3, safe3 = sweep.make_resolvers(conf)
    corrupt_claim = tracking.ResourceClaim(kind="worktree", ref=ref_corrupt, state="active")
    # First and repeated lookups through the SAME index must stay fail-closed
    # (never clearing _unreadable at EOF to fall back to branch containment).
    assert safe3(corrupt_claim) is None
    assert safe3(corrupt_claim) is None
    assert safe3(corrupt_claim) is None


def test_claims_sweep_apply_partial_refusal_with_clean_noop_record_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    tdir, _conf = _setup_project(tmp_path, monkeypatch)
    _make_record(tdir, "wt-a-refused", resources=[])
    _make_record(tdir, "wt-b-clean-noop", resources=[])

    def _gate(rec: tracking.WorktreeRecord, _config: cfg.Config) -> None:
        if rec.worktree_id == "wt-a-refused":
            raise execution_spaces.ExecutionSpaceError(
                "record belongs to a different execution space/platform",
            )

    monkeypatch.setattr(claims_sweep_cli, "require_record_mutation", _gate)
    monkeypatch.setattr(
        sweep, "make_resolvers",
        lambda _cfg: (lambda _c: None, lambda _c: None),
    )
    rc = claims_cli._claims_sweep(argparse.Namespace(apply=True, json=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["count"] == 0
    assert out["skipped_count"] == 1
    assert "error" not in out


def test_lease_session_applies_acquisition_budget_during_settings_and_store_setup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import git_acquisition_budget

    observed_deadlines: list[float | None] = []
    fake_settings = lease_config.LeaseSettings(
        origin="https://store.example.test/leases.git",
        auth_remote="origin",
        auth_cwd="/tmp/repo",
    )

    def _load_settings() -> lease_config.LeaseSettings:
        observed_deadlines.append(git_acquisition_budget.remaining_timeout(None))
        return fake_settings

    def _auth_args(remote: str, *, cwd: Any) -> list[str]:
        observed_deadlines.append(git_acquisition_budget.remaining_timeout(None))
        raise TimeoutError("worktree source preparation exceeded its fetch deadline")

    monkeypatch.setattr(task_claim_registry, "load_task_claim_settings", _load_settings)
    monkeypatch.setattr(git_ops, "_auth_config_args", _auth_args)

    session = sweep_lease.LeaseSweepSession(None, lease_budget_seconds=3.0)
    assert session.lease_disposition("task", "t-1") is None
    # Both settings load and GitLeaseStore auth setup observed the bounded budget.
    assert len(observed_deadlines) == 2
    assert all(rem is not None and 0 < rem <= 3.5 for rem in observed_deadlines)
    # Subsequent claims short-circuit without re-running timed-out auth setup.
    assert session.lease_disposition("task", "t-2") is None
    assert len(observed_deadlines) == 2


def test_mixed_version_residents_bypassed_for_reopening_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import (
        locks,
        resident_recovery,
        status_monitor_runtime,
        tracking_claim_write,
        tracking_disposition_write,
        tracking_write,
    )

    assert tracking_write._VERB_VERSIONS["claim_add"] >= 6
    assert tracking_write._VERB_VERSIONS["status_disposition_write"] >= 4

    tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)
    monkeypatch.setattr(
        git_ops, "git",
        lambda *_a, **_k: subprocess.CompletedProcess([], 1, "", ""),
    )

    child_ref = "worker-a/demo/wt-mixed-reopen"
    rec = _make_record(tdir, "wt-mixed-reopen")
    rec.status = "finalized"
    tracking.save_record(rec, tdir / "wt-mixed-reopen.yaml")
    claim_history.record_worktree_finalized(
        child_ref, worktree_id="wt-mixed-reopen", machine="worker-a", project="demo",
    )

    # A pre-change resident advertising claim_add v5 and status_disposition_write v3
    # MUST NOT receive the request; dispatch falls back to local v6/v4 invalidation.
    sent_to_legacy: list[str] = []

    def _legacy_receiver(verb: str, _args: dict[str, Any]) -> dict[str, Any]:
        sent_to_legacy.append(verb)
        return {"ok": True}

    server = tracking_write.start_server(_legacy_receiver)
    server.start()
    try:
        fields = tracking_write.rendezvous_fields(server)
        fields["tracking_write_verb_versions"]["claim_add"] = 5
        fields["tracking_write_verb_versions"]["status_disposition_write"] = 3
        monkeypatch.setattr(locks, "read_lock", lambda *_a: fields)
        monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: False)
        monkeypatch.setattr(
            tracking_claim_write, "_apply_claim_add_guard",
            lambda *_a, **_k: None, raising=False,
        )
        res = resident_recovery.dispatch_claim(
            "claim_add",
            {
                "worktree_id": "wt-mixed-reopen",
                "yaml_path": str(tdir / "wt-mixed-reopen.yaml"),
                "kind": "pr",
                "ref": "o/r#99",
                "note": "reopen",
                "session_id": "sess-1",
            },
        )
        assert res.get("ok") is True
        assert sent_to_legacy == []

        # Local v6 writer reopened the record AND invalidated the finalization proof.
        assert tracking.load_record(tdir / "wt-mixed-reopen.yaml").status == "active"
        (tdir / "wt-mixed-reopen.yaml").unlink()
        assert sweep.safe_of(
            tracking.ResourceClaim(kind="worktree", ref=child_ref, state="active"), conf,
        ) is None

        # status_disposition_write v3 is likewise bypassed when min_version=4 is required.
        rec2 = _make_record(tdir, "wt-mixed-disp")
        rec2.status = "finalized"
        tracking.save_record(rec2, tdir / "wt-mixed-disp.yaml")
        disp_ref = "worker-a/demo/wt-mixed-disp"
        claim_history.record_worktree_finalized(
            disp_ref, worktree_id="wt-mixed-disp", machine="worker-a", project="demo",
        )
        res2 = tracking_write.dispatch(
            "status_disposition_write",
            {
                "worktree_id": "wt-mixed-disp",
                "yaml_path": str(tdir / "wt-mixed-disp.yaml"),
                "follow_up": True,
                "project": "demo",
            },
            read_lock_data=lambda: fields,
            ensure_monitor=None,
            boot_wait_s=0,
            min_version=4,
        )
        assert res2.get("ok") is True
        assert sent_to_legacy == []
        assert tracking.load_record(tdir / "wt-mixed-disp.yaml").status == "active"
        (tdir / "wt-mixed-disp.yaml").unlink()
        assert sweep.safe_of(
            tracking.ResourceClaim(kind="worktree", ref=disp_ref, state="active"), conf,
        ) is None
    finally:
        server.close()
    _ = tracking_disposition_write


# ── 3. safe_of() for finalized-then-pruned child worktrees ───────────────────

def test_safe_of_proves_pruned_child_via_durable_claim_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tdir, conf = _setup_project(tmp_path, monkeypatch)
    child_ref = "worker-a/demo/wt-pruned"
    claim = tracking.ResourceClaim(kind="worktree", ref=child_ref, state="active")

    # Child tracking YAML does not exist -> (None, True)
    assert sweep.load_claim_child_record(child_ref, conf) == (None, True)

    # Without durable evidence -> fails closed (None).
    monkeypatch.setattr(claim_history, "history_for_ref", lambda _ref: [])
    monkeypatch.setattr(git_ops, "git", _git_no_branch_clean_worktrees)
    assert sweep.safe_of(claim, conf) is None

    # Durable history showing finalized transition -> proves safe (True).
    monkeypatch.setattr(
        claim_history, "history_for_ref",
        lambda ref: [
            {"ts": "2026-01-01T00:00:00+00:00", "kind": "worktree", "ref": child_ref, "event": "claimed"},
            {"ts": "2026-01-01T01:00:00+00:00", "kind": "worktree", "ref": child_ref, "event": "released", "note": "finalized"},
        ] if ref == child_ref else [],
    )
    assert sweep.safe_of(claim, conf) is True

    # Re-claimed AFTER an earlier release -> NOT proven safe (None).
    monkeypatch.setattr(
        claim_history, "history_for_ref",
        lambda ref: [
            {"ts": "2026-01-01T01:00:00+00:00", "kind": "worktree", "ref": child_ref, "event": "released", "note": "finalized"},
            {"ts": "2026-01-01T02:00:00+00:00", "kind": "worktree", "ref": child_ref, "event": "claimed"},
        ] if ref == child_ref else [],
    )
    assert sweep.safe_of(claim, conf) is None

    # Abandoned / orphaned note -> NOT proven safe (None).
    monkeypatch.setattr(
        claim_history, "history_for_ref",
        lambda ref: [
            {"ts": "2026-01-01T01:00:00+00:00", "kind": "worktree", "ref": child_ref, "event": "released", "note": "abandoned"},
        ] if ref == child_ref else [],
    )
    assert sweep.safe_of(claim, conf) is None


def test_safe_of_proves_pruned_child_via_upstream_branch_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _tdir, conf = _setup_project(tmp_path, monkeypatch)
    child_ref = "worker-a/demo/wt-merged-branch"
    claim = tracking.ResourceClaim(kind="worktree", ref=child_ref, state="active")

    monkeypatch.setattr(claim_history, "history_for_ref", lambda _ref: [])
    monkeypatch.setattr(
        git_ops, "git",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, "abc123\n", ""),
    )
    monkeypatch.setattr(
        finalize, "_is_content_on_upstream",
        lambda branch, upstream, *, cwd: branch == "refs/heads/worktree/wt-merged-branch",
    )
    assert sweep.safe_of(claim, conf) is True

    # Branch exists but is NOT contained on upstream -> fails closed (None).
    monkeypatch.setattr(
        finalize, "_is_content_on_upstream",
        lambda branch, upstream, *, cwd: False,
    )
    assert sweep.safe_of(claim, conf) is None

    # Cross-machine missing child -> unjudgeable -> fails closed (None).
    foreign_claim = tracking.ResourceClaim(
        kind="worktree", ref="other-host/demo/wt-merged-branch", state="active",
    )
    assert sweep.safe_of(foreign_claim, conf) is None

    # Missing YAML with a surviving checkout directory must fail closed even
    # when the branch matches upstream.
    monkeypatch.setattr(
        finalize, "_is_content_on_upstream",
        lambda branch, upstream, *, cwd: True,
    )
    surviving_dir = tmp_path / ".demo" / "wt-merged-branch"
    surviving_dir.mkdir(parents=True)
    assert sweep.safe_of(claim, conf) is None
    surviving_dir.rmdir()

    # Surviving linked worktree registered on that branch at another path also fails closed.
    def _git_with_worktree(*args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("worktree", "list"):
            return subprocess.CompletedProcess(
                list(args), 0,
                "worktree /other/dirty-checkout\nbranch refs/heads/worktree/wt-merged-branch\n",
                "",
            )
        return subprocess.CompletedProcess(list(args), 0, "abc123\n", "")

    monkeypatch.setattr(git_ops, "git", _git_with_worktree)
    assert sweep.safe_of(claim, conf) is None


def test_claims_sweep_apply_spares_pruned_child_recreated_while_waiting_for_parent_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from contextlib import contextmanager

    tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)
    monkeypatch.setattr(git_ops, "git", _git_no_branch_clean_worktrees)

    child_ref = "worker-a/demo/wt-raced-child"
    claim_history.record_worktree_finalized(
        child_ref, worktree_id="wt-raced-child", machine="worker-a", project="demo",
    )
    _make_record(
        tdir,
        "wt-parent",
        resources=[tracking.ResourceClaim(kind="worktree", ref=child_ref, state="active")],
    )
    monkeypatch.setattr(claims_sweep_cli, "require_record_mutation", lambda *_a, **_k: None)

    real_lock = tracking._RecordLock
    recreated = False

    @contextmanager
    def _interleaving_lock(path: Path, **kwargs: Any) -> Any:
        nonlocal recreated
        if path.name == "wt-parent.yaml" and not recreated:
            recreated = True
            # Child is recreated + history invalidated while sweep waits for parent lock.
            tracking.create_new_record(
                "wt-raced-child",
                "worktree/wt-raced-child",
                str(tdir.parent / "wt-raced-child"),
                "demo",
                "worker-a",
                cfg.detect_platform(),
                tdir,
            )
        with real_lock(path, **kwargs):
            yield

    monkeypatch.setattr(tracking, "_RecordLock", _interleaving_lock)
    rc = claims_cli._claims_sweep(argparse.Namespace(apply=True, json=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["count"] == 0
    # Parent's worktree claim was SPARED because child presence/history changed before commit.
    parent = tracking.load_record(tdir / "wt-parent.yaml")
    assert parent.resources[0].state == obligations.ACTIVE


def test_follow_up_add_and_effort_bind_register_v2_invalidation_capable_writers() -> None:
    from agent_worktrees import (
        tracking_effort_binding_write,
        tracking_followup_write,
        tracking_write,
    )

    _ = (tracking_effort_binding_write, tracking_followup_write)
    assert tracking_write._VERB_VERSIONS["follow_up_add"] >= 2
    assert tracking_write._VERB_VERSIONS["effort_bind"] >= 2


def test_history_proven_child_spares_surviving_checkout_and_reuses_census_and_invalidates_stale_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)

    census_calls = 0

    def _counting_git(*args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal census_calls
        if args[:2] == ("worktree", "list"):
            census_calls += 1
            return subprocess.CompletedProcess(list(args), 0, "", "")
        return subprocess.CompletedProcess(list(args), 1, "", "")

    monkeypatch.setattr(git_ops, "git", _counting_git)

    # 1) History-proven child with a surviving checkout dir MUST fail closed (None).
    ref_retained = "worker-a/demo/wt-retained-dirty"
    claim_history.record_worktree_finalized(
        ref_retained, worktree_id="wt-retained-dirty", machine="worker-a", project="demo",
    )
    retained_dir = tmp_path / ".demo" / "wt-retained-dirty"
    retained_dir.mkdir(parents=True)
    assert sweep.safe_of(
        tracking.ResourceClaim(kind="worktree", ref=ref_retained, state="active"), conf,
    ) is None
    retained_dir.rmdir()
    assert sweep.safe_of(
        tracking.ResourceClaim(kind="worktree", ref=ref_retained, state="active"), conf,
    ) is True

    # 2) Per-sweep resolver reuses one `git worktree list` census across 10 pruned children.
    for idx in range(10):
        claim_history.record_worktree_finalized(
            f"worker-a/demo/wt-census-{idx}",
            worktree_id=f"wt-census-{idx}", machine="worker-a", project="demo",
        )
    census_calls = 0
    _gone, safe = sweep.make_resolvers(conf)
    for idx in range(10):
        assert safe(
            tracking.ResourceClaim(
                kind="worktree", ref=f"worker-a/demo/wt-census-{idx}", state="active",
            ),
        ) is True
    assert census_calls == 1

    # 3) A stale active snapshot saved AFTER a concurrent finalization still
    # invalidates the finalization proof inside the locked save transaction.
    stale = _make_record(tdir, "wt-stale-save")
    assert stale.status == "active"
    stale_ref = "worker-a/demo/wt-stale-save"
    claim_history.record_worktree_finalized(
        stale_ref, worktree_id="wt-stale-save", machine="worker-a", project="demo",
    )
    tracking.save_record(stale, tdir / "wt-stale-save.yaml")
    (tdir / "wt-stale-save.yaml").unlink()
    assert sweep.safe_of(
        tracking.ResourceClaim(kind="worktree", ref=stale_ref, state="active"), conf,
    ) is None


def test_bare_uuid_reconciles_both_explicit_authorities_even_when_default_returns_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uuid_legacy = "550e8400-e29b-41d4-a716-446655440777"
    responses: dict[str, dict[str, Any]] = {
        # Legacy default provider says completed, but central still has it queued -> MUST SPARE!
        f"dispatch-task:{uuid_legacy}": {"available": True, "exists": True, "state": "completed"},
        f"dispatch-local-task:{uuid_legacy}": {"available": True, "exists": True, "state": "completed"},
        f"dispatch-central-task:{uuid_legacy}": {"available": True, "exists": True, "state": "queued"},
    }
    monkeypatch.setattr(
        claim_providers, "discover_claim_providers",
        lambda *_a, **_k: (
            {
                "dispatch-task": object(),
                "dispatch-local-task": object(),
                "dispatch-central-task": object(),
            },
            [],
        ),
    )
    monkeypatch.setattr(
        claim_providers, "resolve_claim_status",
        lambda ref, **_k: responses[ref],
    )
    assert sweep_lease.LeaseSweepSession(None).task_provider_terminal(uuid_legacy) is None
    # Legacy prefixed `dispatch-task:<uuid>` MUST also reconcile both explicit authorities.
    assert sweep_lease.LeaseSweepSession(None).task_provider_terminal(
        f"dispatch-task:{uuid_legacy}",
    ) is None


def test_linked_checkout_branch_switch_invalidates_census_and_git_dir_env_is_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import git_repository_environment

    _tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)

    # Create a fake anchor .git/worktrees/other-wt/HEAD (outside worktree_root).
    wt_head = tmp_path / ".git" / "worktrees" / "other-wt" / "HEAD"
    wt_head.parent.mkdir(parents=True)
    wt_head.write_text("ref: refs/heads/worktree/unrelated\n", encoding="utf-8")

    # Track whether git_ops.git ran inside repository_identity_scope().
    scoped_flags: list[bool] = []
    current_branch = {"name": "refs/heads/worktree/unrelated"}

    def _git_spy(*args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        scoped_flags.append(git_repository_environment._identity_scoped.get())
        if args[:2] == ("worktree", "list"):
            return subprocess.CompletedProcess(
                list(args), 0,
                f"worktree /external/other-wt\nbranch {current_branch['name']}\n",
                "",
            )
        return subprocess.CompletedProcess(list(args), 1, "", "")

    monkeypatch.setattr(git_ops, "git", _git_spy)
    monkeypatch.setenv("GIT_DIR", "/some/unrelated/repo/.git")
    monkeypatch.setenv("GIT_WORK_TREE", "/some/unrelated/repo")

    ref_a = "worker-a/demo/wt-switched"
    claim_history.record_worktree_finalized(
        ref_a, worktree_id="wt-switched", machine="worker-a", project="demo",
    )
    _gone, safe = sweep.make_resolvers(conf)
    claim_a = tracking.ResourceClaim(kind="worktree", ref=ref_a, state="active")
    assert safe(claim_a) is True
    assert scoped_flags and all(scoped_flags)

    # Simulate an existing linked checkout outside worktree_root switching its
    # HEAD onto worktree/wt-switched (mutating nested HEAD, NOT worktrees dir mtime).
    current_branch["name"] = "refs/heads/worktree/wt-switched"
    wt_head.write_text("ref: refs/heads/worktree/wt-switched\n", encoding="utf-8")
    assert safe(claim_a) is None

    # Outside-root retained checkout on a renamed/detached branch recorded with
    # finalization evidence MUST be spared while that checkout directory exists.
    outside_checkout = tmp_path / "external-checkouts" / "custom-dir"
    outside_checkout.mkdir(parents=True)
    ref_ext = "worker-a/demo/wt-outside-detached"
    claim_history.record_worktree_finalized(
        ref_ext,
        worktree_id="wt-outside-detached",
        machine="worker-a",
        project="demo",
        worktree_path=str(outside_checkout),
        branch="feature/renamed-branch",
    )
    ext_claim = tracking.ResourceClaim(kind="worktree", ref=ref_ext, state="active")
    assert safe(ext_claim) is None
    outside_checkout.rmdir()
    assert safe(ext_claim) is True


def test_claims_sweep_apply_spares_pruned_child_when_linked_checkout_switches_branch_before_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from contextlib import contextmanager

    tdir, conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)
    monkeypatch.setattr(git_ops, "git", _git_no_branch_clean_worktrees)

    wt_head = tmp_path / ".git" / "worktrees" / "other-wt" / "HEAD"
    wt_head.parent.mkdir(parents=True)
    wt_head.write_text("ref: refs/heads/worktree/unrelated\n", encoding="utf-8")

    child_ref = "worker-a/demo/wt-raced-branch"
    claim_history.record_worktree_finalized(
        child_ref, worktree_id="wt-raced-branch", machine="worker-a", project="demo",
    )
    _make_record(
        tdir,
        "wt-parent",
        resources=[tracking.ResourceClaim(kind="worktree", ref=child_ref, state="active")],
    )
    monkeypatch.setattr(claims_sweep_cli, "require_record_mutation", lambda *_a, **_k: None)

    real_lock = tracking._RecordLock
    switched = False

    @contextmanager
    def _branch_switching_lock(path: Path, **kwargs: Any) -> Any:
        nonlocal switched
        if path.name == "wt-parent.yaml" and not switched:
            switched = True
            # Existing linked checkout switches onto the child's branch while
            # sweep waits for parent lock (mutates nested HEAD, not worktrees dir).
            wt_head.write_text("ref: refs/heads/worktree/wt-raced-branch\n", encoding="utf-8")
        with real_lock(path, **kwargs):
            yield

    monkeypatch.setattr(tracking, "_RecordLock", _branch_switching_lock)
    rc = claims_cli._claims_sweep(argparse.Namespace(apply=True, json=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["count"] == 0
    parent = tracking.load_record(tdir / "wt-parent.yaml")
    assert parent.resources[0].state == obligations.ACTIVE


def test_claims_sweep_apply_spares_pruned_child_when_branch_ref_advances_before_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from contextlib import contextmanager

    tdir, _conf = _setup_project(tmp_path, monkeypatch)
    history_file = tmp_path / "claim-history.jsonl"
    monkeypatch.setattr(claim_history, "history_path", lambda: history_file)

    loose_ref = tmp_path / ".git" / "refs" / "heads" / "worktree" / "wt-advancing"
    loose_ref.parent.mkdir(parents=True)
    loose_ref.write_text("a" * 40 + "\n", encoding="utf-8")

    def _git_branch_contained(*args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ("worktree", "list"):
            return subprocess.CompletedProcess(list(args), 0, "", "")
        return subprocess.CompletedProcess(list(args), 0, "a" * 40 + "\n", "")

    monkeypatch.setattr(git_ops, "git", _git_branch_contained)
    monkeypatch.setattr(
        finalize, "_is_content_on_upstream",
        lambda branch, upstream, *, cwd: True,
    )

    child_ref = "worker-a/demo/wt-advancing"
    _make_record(
        tdir,
        "wt-parent",
        resources=[tracking.ResourceClaim(kind="worktree", ref=child_ref, state="active")],
    )
    monkeypatch.setattr(claims_sweep_cli, "require_record_mutation", lambda *_a, **_k: None)

    real_lock = tracking._RecordLock
    advanced = False

    @contextmanager
    def _branch_advancing_lock(path: Path, **kwargs: Any) -> Any:
        nonlocal advanced
        if path.name == "wt-parent.yaml" and not advanced:
            advanced = True
            # Child branch tip advances with unmerged work while waiting for parent lock.
            loose_ref.write_text("b" * 40 + "\n", encoding="utf-8")
        with real_lock(path, **kwargs):
            yield

    monkeypatch.setattr(tracking, "_RecordLock", _branch_advancing_lock)
    rc = claims_cli._claims_sweep(argparse.Namespace(apply=True, json=True))
    assert rc == 0
    out = json.loads(capfd.readouterr().out)
    assert out["count"] == 0
    parent = tracking.load_record(tdir / "wt-parent.yaml")
    assert parent.resources[0].state == obligations.ACTIVE
