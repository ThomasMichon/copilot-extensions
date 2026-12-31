"""Regression tests for sibling-first managed teardown of terminal paired worktrees."""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
from pathlib import Path
from typing import Any, Literal

import pytest

from agent_worktrees import (
    __main__ as cli,
    _terminal_pair_teardown,
    claim_providers,
    config as cfg,
    config_authority,
    reap_cli,
    resource_producer as producer,
    session_tracking_cli,
    sessions,
    terminal_conclusion as tc,
    terminal_pair_progress as tpp,
    tracking,
)
from agent_worktrees.tracking_producer_write import apply_resource_producer


def _init_git_repo(tmp_path: Path, name: str) -> tuple[Path, Path]:
    remote = tmp_path / f"{name}-remote.git"
    anchor = tmp_path / f"{name}-anchor"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(anchor)], check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=anchor, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=anchor, check=True)
    (anchor / "README.md").write_text(f"# {name}\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=anchor, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=anchor, check=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=anchor, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=anchor, check=True, capture_output=True)
    return remote, anchor


def _add_worktree(anchor: Path, wt_root: Path, wt_id: str) -> Path:
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / wt_id
    branch = f"worktree/{wt_id}"
    subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(wt_path), "origin/main"],
        cwd=anchor,
        check=True,
        capture_output=True,
    )
    return wt_path


def _setup_two_project_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sibling_status: Literal["active", "finalized"] = "finalized",
    sibling_resources: list[tracking.ResourceClaim] | None = None,
) -> dict[str, Any]:
    machine = "host-a"
    platform = cfg.detect_platform()
    harness_id = "harness-wt-1111"
    sibling_id = "harness-wt-1111-k"

    _h_remote, h_anchor = _init_git_repo(tmp_path, "harness")
    _k_remote, k_anchor = _init_git_repo(tmp_path, "knowledge")
    h_wt_root = tmp_path / "harness-worktrees"
    k_wt_root = tmp_path / "knowledge-worktrees"
    h_wt_path = _add_worktree(h_anchor, h_wt_root, harness_id)
    k_wt_path = _add_worktree(k_anchor, k_wt_root, sibling_id)

    projects_root = tmp_path / "projects"
    h_tracking = projects_root / "harness" / "worktrees"
    k_tracking = projects_root / "knowledge" / "worktrees"
    h_tracking.mkdir(parents=True, exist_ok=True)
    k_tracking.mkdir(parents=True, exist_ok=True)

    h_repo = cfg.RepoConfig(
        anchor=str(h_anchor),
        worktree_root=str(h_wt_root),
        default_branch="main",
        remote="origin",
    )
    k_repo = cfg.RepoConfig(
        anchor=str(k_anchor),
        worktree_root=str(k_wt_root),
        default_branch="main",
        remote="origin",
    )
    configs: dict[str, cfg.Config] = {}

    monkeypatch.setattr(cfg, "project_dir", lambda name=None: projects_root / str(name))
    monkeypatch.setattr(cfg, "load_project_config", lambda name, **kw: configs[name])
    monkeypatch.setattr(
        config_authority,
        "load_project_authority_config",
        lambda name=None, **kw: configs[str(name or "harness")],
    )
    monkeypatch.setattr(cfg, "active_project", lambda: "harness")
    monkeypatch.setattr(
        tc,
        "dispatch_creator_matches",
        lambda _rec: True,
    )
    monkeypatch.setattr(
        session_tracking_cli,
        "_find_tracking_file_exact",
        lambda raw: (h_tracking / f"{raw}.yaml") if raw == harness_id else None,
    )
    monkeypatch.setattr(
        session_tracking_cli,
        "_project_for_tracking_file",
        lambda path: "harness" if path.parent == h_tracking else "knowledge",
    )
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: {})
    monkeypatch.setattr(sessions, "_mux_session_activity", lambda: {})
    monkeypatch.setattr(sessions, "has_mux_session", lambda _wt: False)
    monkeypatch.setattr(
        sessions,
        "scan_sessions_fast",
        lambda _recs: sessions.SessionContext(),
    )

    h_yaml = h_tracking / f"{harness_id}.yaml"
    k_yaml = k_tracking / f"{sibling_id}.yaml"
    k_rec = tracking.create_new_record(
        sibling_id,
        f"worktree/{sibling_id}",
        str(k_wt_path),
        "knowledge",
        machine,
        platform,
        k_tracking,
    )
    owner_machine = k_rec.execution_machine
    h_config = cfg.Config(
        srcroot=str(tmp_path),
        machine=owner_machine,
        platform=platform,
        repo_name="harness",
        repos={"harness": h_repo},
    )
    k_config = cfg.Config(
        srcroot=str(tmp_path),
        machine=owner_machine,
        platform=platform,
        repo_name="knowledge",
        repos={"knowledge": k_repo},
    )
    configs["harness"] = h_config
    configs["knowledge"] = k_config
    h_ref = tracking.format_claim_ref(owner_machine, "harness", harness_id)
    k_ref = tracking.format_claim_ref(owner_machine, "knowledge", sibling_id)
    attempt = tracking.DispatchAttempt(
        task_id="task-1856",
        reservation_key="res-1856",
        attempt=1,
        driver="agent-dispatch",
        supervisor="agent-dispatch",
        creator_machine=owner_machine,
    )
    h_rec = tracking.create_new_record(
        harness_id,
        f"worktree/{harness_id}",
        str(h_wt_path),
        "harness",
        machine,
        platform,
        h_tracking,
        dispatch_attempt=attempt,
    )
    k_rec.status = sibling_status
    k_rec.kind = "session"
    k_rec.owner_ref = h_ref
    k_rec.pair_id = "pair-1856"
    k_rec.pair_role = "knowledge"
    k_rec.pair_ref = h_ref
    k_rec.pair_kind = "worktree"
    k_rec.resources = list(sibling_resources or [])
    tracking.save_record(k_rec, k_yaml)

    h_rec.status = "active"
    h_rec.kind = "bridge"
    h_rec.owner = "agent-dispatch"
    h_rec.origin = "delegate"
    h_rec.pair_id = "pair-1856"
    h_rec.pair_role = "harness"
    h_rec.pair_ref = k_ref
    h_rec.pair_kind = "worktree"
    h_rec.resources = [
        tracking.ResourceClaim(
            kind="worktree",
            ref=k_ref,
            state="at-rest" if sibling_status == "finalized" else "active",
        )
    ]
    tracking.save_record(h_rec, h_yaml)
    return {
        "harness_id": harness_id,
        "sibling_id": sibling_id,
        "h_ref": h_ref,
        "k_ref": k_ref,
        "h_yaml": h_yaml,
        "k_yaml": k_yaml,
        "h_wt_path": h_wt_path,
        "k_wt_path": k_wt_path,
        "h_config": h_config,
        "k_config": k_config,
        "h_repo": h_repo,
        "k_repo": k_repo,
    }


def test_conclude_disposable_remove_sweeps_finalized_knowledge_sibling_before_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Two-project end-to-end teardown: knowledge sibling is removed FIRST,
    then harness primary is removed SECOND, clearing both checkouts, branches,
    tracking YAMLs, and .terminal-pair.json receipts in one call."""
    env = _setup_two_project_pair(tmp_path, monkeypatch)
    sweep_order: list[tuple[str, set[str]]] = []
    real_sweep = reap_cli.sweep_managed_worktrees

    def tracking_sweep(**kwargs: Any) -> dict[str, Any]:
        sweep_order.append((kwargs["config"].repo_name, set(kwargs["worktree_ids"])))
        return real_sweep(**kwargs)

    monkeypatch.setattr(cli, "sweep_managed_worktrees", tracking_sweep)

    args = argparse.Namespace(
        worktree_id=env["harness_id"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
        creation_nonce=None,
        remove=True,
    )
    assert cli.cmd_conclude_disposable(args) == 0

    payload = json.loads(capfd.readouterr().out)
    assert payload["action"] == "removed"
    assert payload["managed_gc_eligible"] is False
    assert payload["pair_sibling_removal"]["id"] == env["sibling_id"]
    assert payload["removal"]["id"] == env["harness_id"]
    assert sweep_order == [
        ("knowledge", {env["sibling_id"]}),
        ("harness", {env["harness_id"]}),
    ]
    assert not env["k_wt_path"].exists()
    assert not env["h_wt_path"].exists()
    assert not env["k_yaml"].exists()
    assert not env["h_yaml"].exists()
    assert not tpp.receipt_path(env["k_yaml"]).exists()
    assert not tpp.receipt_path(env["h_yaml"]).exists()


def test_conclude_disposable_remove_recovers_on_retry_after_discharged_sibling_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """When Attempt 1 skips sibling removal (e.g. dirty work / transient lock)
    after pair_* fields are discharged, primary is preserved; Attempt 2 retries
    cleanly from the retained primary receipt and removes sibling then primary."""
    env = _setup_two_project_pair(tmp_path, monkeypatch)
    real_sweep = reap_cli.sweep_managed_worktrees
    block_sibling = {"active": True}

    def flaky_sweep(**kwargs: Any) -> dict[str, Any]:
        if block_sibling["active"] and env["sibling_id"] in kwargs["worktree_ids"]:
            return {
                "removed": [],
                "skipped": [{"id": env["sibling_id"], "reason": "dirty-work"}],
            }
        return real_sweep(**kwargs)

    monkeypatch.setattr(cli, "sweep_managed_worktrees", flaky_sweep)

    args = argparse.Namespace(
        worktree_id=env["harness_id"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
        creation_nonce=None,
        remove=True,
    )
    # Attempt 1: sibling skipped -> primary MUST stay preserved.
    assert cli.cmd_conclude_disposable(args) == 1
    err_payload = json.loads(capfd.readouterr().out)
    assert "terminal-pair-sibling-gc-pending (dirty-work)" in err_payload["error"]
    assert env["h_yaml"].exists() and env["k_yaml"].exists()
    assert not tracking.load_record(env["h_yaml"]).is_paired
    assert not tracking.load_record(env["k_yaml"]).is_paired

    # Attempt 2: blocker clears -> retry resolves sibling via primary receipt
    # and removes sibling first, then harness primary.
    block_sibling["active"] = False
    assert cli.cmd_conclude_disposable(args) == 0
    ok_payload = json.loads(capfd.readouterr().out)
    assert ok_payload["action"] == "removed"
    assert not env["k_yaml"].exists()
    assert not env["h_yaml"].exists()


def test_conclude_disposable_remove_handles_retained_artifact_sibling_retirement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """When the finalized knowledge sibling retains artifact metadata, managed
    GC retires it to an archived tombstone (preserving its artifact ledger) and
    the primary recognizes verified retirement instead of stalling forever."""
    env = _setup_two_project_pair(tmp_path, monkeypatch, sibling_status="active")

    def _call_producer(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        return apply_resource_producer(
            {
                "schema": producer.SCHEMA,
                "version": 1,
                "yaml_path": str(env["k_yaml"]),
                "owner_ref": env["k_ref"],
                "operation": operation,
                "input": payload,
            }
        )

    reserved = _call_producer(
        "reserve",
        {
            "kind": "artifact",
            "namespace": "scratch",
            "lifetime": producer.ARTIFACT_LIFETIME,
            "recovery": {"allocation": "opaque"},
        },
    )
    assert reserved.get("ok"), reserved
    permit = _call_producer("begin", {"token": reserved["token"]})
    assert permit.get("ok"), permit
    artifact_identity = {"immutable_id": "retained-1856", "daemon": "opaque"}
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda ref: {
            "available": True,
            "exists": True,
            "producer_verification": {
                "version": 1,
                "subject": ref,
                "identity": copy.deepcopy(artifact_identity),
                "allocation_finished": True,
                "work_settled": True,
                "retention": {
                    "class": "disposable-scratch",
                    "cleanup": "explicit-owner-pass",
                },
            },
        },
    )
    bound = _call_producer(
        "bind",
        {
            "token": reserved["token"],
            "identity": artifact_identity,
        },
    )
    assert bound.get("ok"), bound
    retained = _call_producer("retain", {"token": bound["token"]})
    assert retained.get("ok") and retained["phase"] == "retained", retained
    k_rec = tracking.load_record(env["k_yaml"])
    k_rec.status = "finalized"
    tracking.save_record(k_rec, env["k_yaml"])
    h_rec = tracking.load_record(env["h_yaml"])
    h_rec.resources[0].state = "at-rest"
    tracking.save_record(h_rec, env["h_yaml"])
    monkeypatch.setattr(cli, "sweep_managed_worktrees", reap_cli.sweep_managed_worktrees)

    args = argparse.Namespace(
        worktree_id=env["harness_id"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
        creation_nonce=None,
        remove=True,
    )
    assert cli.cmd_conclude_disposable(args) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["action"] == "removed", payload
    assert not env["k_wt_path"].exists()
    assert not env["h_wt_path"].exists()
    assert not env["h_yaml"].exists()
    # Retained artifact ledger stays archived on disk with reaped_at stamped,
    # while its reciprocal .terminal-pair.json receipt is discharged so later
    # collection after artifact close is not blocked by a missing primary.
    assert env["k_yaml"].exists()
    assert not tpp.receipt_path(env["k_yaml"]).exists()
    archived = tracking.load_record(env["k_yaml"])
    assert archived.status == "archived"
    assert archived.reaped_at
    assert tpp.gc_preservation_reason(env["h_yaml"]) is None
    assert tpp.gc_preservation_reason(env["k_yaml"]) is None


def test_primary_retry_succeeds_after_retired_sibling_closes_last_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """If primary removal is interrupted after the artifact-retaining sibling
    is retired and the sibling's last retained artifact is subsequently closed,
    retrying primary teardown still recognizes the durable retirement and
    completes primary removal."""
    env = _setup_two_project_pair(tmp_path, monkeypatch, sibling_status="active")

    def _call_producer(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        return apply_resource_producer(
            {
                "schema": producer.SCHEMA,
                "version": 1,
                "yaml_path": str(env["k_yaml"]),
                "owner_ref": env["k_ref"],
                "operation": operation,
                "input": payload,
            }
        )

    reserved = _call_producer(
        "reserve",
        {
            "kind": "artifact",
            "namespace": "scratch",
            "lifetime": producer.ARTIFACT_LIFETIME,
            "recovery": {"allocation": "opaque"},
        },
    )
    assert reserved.get("ok"), reserved
    assert _call_producer("begin", {"token": reserved["token"]}).get("ok")
    artifact_identity = {"immutable_id": "retained-close-1856", "daemon": "opaque"}
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda ref: {
            "available": True,
            "exists": True,
            "producer_verification": {
                "version": 1,
                "subject": ref,
                "identity": copy.deepcopy(artifact_identity),
                "allocation_finished": True,
                "work_settled": True,
                "retention": {
                    "class": "disposable-scratch",
                    "cleanup": "explicit-owner-pass",
                },
            },
        },
    )
    bound = _call_producer(
        "bind",
        {"token": reserved["token"], "identity": artifact_identity},
    )
    assert bound.get("ok"), bound
    assert _call_producer("retain", {"token": bound["token"]}).get("ok")
    k_rec = tracking.load_record(env["k_yaml"])
    k_rec.status = "finalized"
    tracking.save_record(k_rec, env["k_yaml"])
    h_rec = tracking.load_record(env["h_yaml"])
    h_rec.resources[0].state = "at-rest"
    tracking.save_record(h_rec, env["h_yaml"])

    real_sweep = reap_cli.sweep_managed_worktrees
    block_primary = {"active": True}

    def flaky_primary_sweep(**kwargs: Any) -> dict[str, Any]:
        if block_primary["active"] and env["harness_id"] in kwargs["worktree_ids"]:
            return {
                "removed": [],
                "skipped": [{"id": env["harness_id"], "reason": "lifecycle-busy"}],
            }
        return real_sweep(**kwargs)

    monkeypatch.setattr(cli, "sweep_managed_worktrees", flaky_primary_sweep)
    args = argparse.Namespace(
        worktree_id=env["harness_id"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
        creation_nonce=None,
        remove=True,
    )
    # Attempt 1 retires the sibling (and discharges its reciprocal receipt)
    # while primary removal is transiently skipped.
    assert cli.cmd_conclude_disposable(args) == 1
    assert "lifecycle-busy" in json.loads(capfd.readouterr().out)["error"]
    assert env["k_yaml"].exists() and not tpp.receipt_path(env["k_yaml"]).exists()
    assert env["h_yaml"].exists()

    # Now close the sibling's last retained artifact (clearing producer metadata
    # so retains_artifact_metadata() becomes False).
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda ref: {
            "available": True,
            "exists": False,
            "producer_verification": {
                "version": 1,
                "subject": ref,
                "absent": True,
            },
        },
    )
    closed = _call_producer("close", {"token": bound["token"]})
    assert closed.get("ok") and closed["phase"] == "closed", closed
    # Primary retry still recognizes durable retirement and removes primary.
    block_primary["active"] = False
    assert cli.cmd_conclude_disposable(args) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["action"] == "removed", payload
    assert not env["h_yaml"].exists()
    assert not tpp.receipt_path(env["h_yaml"]).exists()
    assert tpp.gc_preservation_reason(env["k_yaml"]) is None


def test_crash_between_sibling_retirement_and_receipt_discharge_recovers_on_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """If teardown crashes after tracking.retire_record() writes the archived
    sibling YAML but before discharge_retired_receipt() unlinks its reciprocal
    .terminal-pair.json, primary stays blocked until retry discharges that
    stale receipt first and then removes primary."""
    env = _setup_two_project_pair(tmp_path, monkeypatch, sibling_status="active")

    def _call_producer(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        return apply_resource_producer(
            {
                "schema": producer.SCHEMA,
                "version": 1,
                "yaml_path": str(env["k_yaml"]),
                "owner_ref": env["k_ref"],
                "operation": operation,
                "input": payload,
            }
        )

    reserved = _call_producer(
        "reserve",
        {
            "kind": "artifact",
            "namespace": "scratch",
            "lifetime": producer.ARTIFACT_LIFETIME,
            "recovery": {"allocation": "opaque"},
        },
    )
    assert reserved.get("ok"), reserved
    assert _call_producer("begin", {"token": reserved["token"]}).get("ok")
    artifact_identity = {"immutable_id": "crash-discharge-1856", "daemon": "opaque"}
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda ref: {
            "available": True,
            "exists": True,
            "producer_verification": {
                "version": 1,
                "subject": ref,
                "identity": copy.deepcopy(artifact_identity),
                "allocation_finished": True,
                "work_settled": True,
                "retention": {
                    "class": "disposable-scratch",
                    "cleanup": "explicit-owner-pass",
                },
            },
        },
    )
    bound = _call_producer(
        "bind",
        {"token": reserved["token"], "identity": artifact_identity},
    )
    assert bound.get("ok"), bound
    assert _call_producer("retain", {"token": bound["token"]}).get("ok")
    k_rec = tracking.load_record(env["k_yaml"])
    k_rec.status = "finalized"
    tracking.save_record(k_rec, env["k_yaml"])
    h_rec = tracking.load_record(env["h_yaml"])
    h_rec.resources[0].state = "at-rest"
    tracking.save_record(h_rec, env["h_yaml"])

    real_discharge = tpp.discharge_retired_receipt
    injected = {"fired": False}

    def fail_discharge(path: Path) -> None:
        if not injected["fired"] and path == env["k_yaml"]:
            injected["fired"] = True
            raise RuntimeError("injected crash before sibling receipt discharge")
        real_discharge(path)

    monkeypatch.setattr(tpp, "discharge_retired_receipt", fail_discharge)
    monkeypatch.setattr(cli, "sweep_managed_worktrees", reap_cli.sweep_managed_worktrees)
    args = argparse.Namespace(
        worktree_id=env["harness_id"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
        creation_nonce=None,
        remove=True,
    )
    # Attempt 1 retires sibling to archived YAML, then crashes before
    # discharging sibling.terminal-pair.json.
    assert cli.cmd_conclude_disposable(args) == 1
    assert "injected crash before sibling receipt discharge" in json.loads(
        capfd.readouterr().out
    )["error"]
    assert env["k_yaml"].exists()
    assert tracking.load_record(env["k_yaml"]).status == "archived"
    assert tpp.receipt_path(env["k_yaml"]).exists()
    assert env["h_yaml"].exists()
    # Read-only guard keeps primary blocked while stale sibling receipt exists.
    assert tpp.gc_preservation_reason(env["h_yaml"]) == "terminal-pair-sibling-gc-pending"

    # Attempt 2 reconciles and discharges the retired sibling's leftover
    # receipt first, then removes primary cleanly.
    assert cli.cmd_conclude_disposable(args) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["action"] == "removed", payload
    assert not tpp.receipt_path(env["k_yaml"]).exists()
    assert not env["h_yaml"].exists()
    assert env["k_yaml"].exists()
    assert tpp.gc_preservation_reason(env["k_yaml"]) is None


def test_pending_sibling_target_rejects_off_project_path_or_missing_reciprocal_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Primary receipt cannot authorize destructive sweeping of an off-project
    path or a sibling lacking its matching reciprocal receipt."""
    env = _setup_two_project_pair(tmp_path, monkeypatch)
    # Conclude without --remove to publish authentic reciprocal receipts.
    result = tc.conclude_disposable_worktree(
        env["h_yaml"],
        env["h_repo"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
    )
    assert result["managed_gc_eligible"] is True
    assert tpp.pending_sibling_target(env["h_yaml"]) == (
        "knowledge",
        env["sibling_id"],
        env["k_yaml"].resolve(),
    )

    # Case 1: missing reciprocal sibling receipt WITHOUT matching digest (or
    # modified sibling YAML) -> refuse destructive target; primary stays blocked.
    sibling_receipt = tpp.receipt_path(env["k_yaml"])
    saved_sibling_receipt = sibling_receipt.read_bytes()
    primary_receipt = tpp.receipt_path(env["h_yaml"])
    saved_primary_receipt = primary_receipt.read_bytes()
    sibling_receipt.unlink()
    primary_without_digest = json.loads(saved_primary_receipt.decode("utf-8"))
    primary_without_digest.pop("sibling_digest", None)
    primary_receipt.write_text(json.dumps(primary_without_digest), encoding="utf-8")
    assert tpp.pending_sibling_target(env["h_yaml"]) is None
    assert tpp.gc_preservation_reason(env["h_yaml"]) == "terminal-pair-sibling-gc-pending"
    primary_receipt.write_bytes(saved_primary_receipt)
    # Even with sibling_digest present, modifying the sibling YAML invalidates
    # crash-recovery when its reciprocal receipt is missing.
    saved_sibling_yaml = env["k_yaml"].read_bytes()
    env["k_yaml"].write_text(
        saved_sibling_yaml.decode("utf-8") + "\ntitle: tampered\n",
        encoding="utf-8",
    )
    assert tpp.pending_sibling_target(env["h_yaml"]) is None
    env["k_yaml"].write_bytes(saved_sibling_yaml)
    sibling_receipt.write_bytes(saved_sibling_receipt)
    assert tpp.pending_sibling_target(env["h_yaml"]) is not None

    # Case 2: tampered sibling_record_path outside canonical project dir
    # (including an archived off-project copy) -> refuse both pending target
    # AND primary GC eligibility.
    rogue_dir = tmp_path / "rogue"
    rogue_dir.mkdir()
    rogue_yaml = rogue_dir / f"{env['sibling_id']}.yaml"
    rogue_yaml.write_bytes(env["k_yaml"].read_bytes())
    tpp.receipt_path(rogue_yaml).write_bytes(saved_sibling_receipt)
    receipt_data = json.loads(primary_receipt.read_text(encoding="utf-8"))
    receipt_data["sibling_record_path"] = str(rogue_yaml.resolve())
    primary_receipt.write_text(json.dumps(receipt_data), encoding="utf-8")

    assert tpp.pending_sibling_target(env["h_yaml"]) is None
    assert tpp.gc_preservation_reason(env["h_yaml"]) == "terminal-pair-sibling-unverified"

    # Even if the off-project copy is archived with reaped_at, _inspect_primary_receipt
    # rejects the off-project path before accepting retirement.
    rogue_rec = tracking.load_record(rogue_yaml)
    rogue_rec.status = "archived"
    rogue_rec.reaped_at = "2026-01-01T00:00:01"
    tracking.save_record(rogue_rec, rogue_yaml)
    assert tpp.gc_preservation_reason(env["h_yaml"]) == "terminal-pair-sibling-unverified"

    # And teardown refuses to remove either the rogue path or the primary.
    swept: list[set[str]] = []

    def recording_sweep(**kwargs: Any) -> dict[str, Any]:
        swept.append(set(kwargs["worktree_ids"]))
        return reap_cli.sweep_managed_worktrees(**kwargs)

    with pytest.raises(RuntimeError, match="terminal-pair-sibling-unverified"):
        _terminal_pair_teardown.teardown_disposable_worktree(
            env["h_yaml"],
            tracking.load_record(env["h_yaml"]),
            env["h_config"],
            dict(result),
            sweep_fn=recording_sweep,
        )
    assert swept == [{env["harness_id"]}]
    assert rogue_yaml.exists()
    assert env["h_yaml"].exists()


def test_crash_between_sibling_receipt_unlink_and_yaml_unlink_recovers_on_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """If the process crashes after launch_seed_state._remove_record_state
    unlinks sibling.terminal-pair.json but before sibling.yaml is unlinked,
    a retry verifies sibling.yaml against primary.terminal-pair.json's
    sibling_digest, completes sibling removal, and then removes primary."""
    env = _setup_two_project_pair(tmp_path, monkeypatch)
    result = tc.conclude_disposable_worktree(
        env["h_yaml"],
        env["h_repo"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
    )
    assert result["managed_gc_eligible"] is True

    # Simulate an abrupt process exit right after unlinking sibling.terminal-pair.json
    # while sibling.yaml remains intact on disk.
    sibling_receipt = tpp.receipt_path(env["k_yaml"])
    assert sibling_receipt.exists()
    sibling_receipt.unlink()
    assert env["k_yaml"].exists()
    assert not sibling_receipt.exists()

    # Verified crash-recovery target matches the exact canonical sibling YAML.
    assert tpp.pending_sibling_target(env["h_yaml"]) == (
        "knowledge",
        env["sibling_id"],
        env["k_yaml"].resolve(),
    )

    monkeypatch.setattr(cli, "sweep_managed_worktrees", reap_cli.sweep_managed_worktrees)
    args = argparse.Namespace(
        worktree_id=env["harness_id"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
        creation_nonce=None,
        remove=True,
    )
    assert cli.cmd_conclude_disposable(args) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["action"] == "removed", payload
    assert not env["k_yaml"].exists()
    assert not env["h_yaml"].exists()
    assert not tpp.receipt_path(env["h_yaml"]).exists()


def test_conclude_disposable_remove_handles_primary_retained_artifact_and_subsequent_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """When the harness primary retains an artifact, retirement discharges its
    verified primary-role receipt once the sibling completes so a later managed
    sweep removes the primary YAML cleanly after the last artifact closes."""
    env = _setup_two_project_pair(tmp_path, monkeypatch)

    def _call_producer(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        return apply_resource_producer(
            {
                "schema": producer.SCHEMA,
                "version": 1,
                "yaml_path": str(env["h_yaml"]),
                "owner_ref": env["h_ref"],
                "operation": operation,
                "input": payload,
            }
        )

    reserved = _call_producer(
        "reserve",
        {
            "kind": "artifact",
            "namespace": "scratch",
            "lifetime": producer.ARTIFACT_LIFETIME,
            "recovery": {"allocation": "opaque"},
        },
    )
    assert reserved.get("ok"), reserved
    assert _call_producer("begin", {"token": reserved["token"]}).get("ok")
    artifact_identity = {"immutable_id": "primary-retained-1856", "daemon": "opaque"}
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda ref: {
            "available": True,
            "exists": True,
            "producer_verification": {
                "version": 1,
                "subject": ref,
                "identity": copy.deepcopy(artifact_identity),
                "allocation_finished": True,
                "work_settled": True,
                "retention": {
                    "class": "disposable-scratch",
                    "cleanup": "explicit-owner-pass",
                },
            },
        },
    )
    bound = _call_producer(
        "bind",
        {"token": reserved["token"], "identity": artifact_identity},
    )
    assert bound.get("ok"), bound
    retained = _call_producer("retain", {"token": bound["token"]})
    assert retained.get("ok") and retained["phase"] == "retained", retained

    monkeypatch.setattr(cli, "sweep_managed_worktrees", reap_cli.sweep_managed_worktrees)
    args = argparse.Namespace(
        worktree_id=env["harness_id"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
        creation_nonce=None,
        remove=True,
    )
    assert cli.cmd_conclude_disposable(args) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["action"] == "removed", payload
    assert not env["k_wt_path"].exists()
    assert not env["k_yaml"].exists()
    assert not tpp.receipt_path(env["k_yaml"]).exists()
    assert not env["h_wt_path"].exists()
    assert env["h_yaml"].exists()
    assert not tpp.receipt_path(env["h_yaml"]).exists()
    archived = tracking.load_record(env["h_yaml"])
    assert archived.status == "archived"
    assert archived.reaped_at
    assert tpp.gc_preservation_reason(env["h_yaml"]) is None

    # Close the primary's last retained artifact, then run a subsequent managed
    # sweep: the archived primary YAML must now be collected cleanly instead of
    # stranding with terminal-pair-primary-changed.
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda ref: {
            "available": True,
            "exists": False,
            "producer_verification": {
                "version": 1,
                "subject": ref,
                "absent": True,
            },
        },
    )
    closed = _call_producer("close", {"token": bound["token"]})
    assert closed.get("ok") and closed["phase"] == "closed", closed
    followup = reap_cli.sweep_managed_worktrees(
        min_idle_secs=0,
        config=env["h_config"],
        tracking_path=env["h_yaml"].parent,
        worktree_ids={env["harness_id"]},
    )
    assert followup["skipped"] == [], followup
    assert any(entry.get("id") == env["harness_id"] for entry in followup["removed"]), followup
    assert not env["h_yaml"].exists()
    assert not tpp.receipt_path(env["h_yaml"]).exists()


def test_crash_between_primary_retirement_and_receipt_discharge_recovers_on_sweep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """If teardown crashes after tracking.retire_record() archives a primary
    with retained artifacts but before discharge_retired_receipt() unlinks the
    primary receipt, subsequent managed sweeps still recover both before and
    after the last artifact closes (while refusing discharge if sibling is not
    completed)."""
    env = _setup_two_project_pair(tmp_path, monkeypatch)

    def _call_producer(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        return apply_resource_producer(
            {
                "schema": producer.SCHEMA,
                "version": 1,
                "yaml_path": str(env["h_yaml"]),
                "owner_ref": env["h_ref"],
                "operation": operation,
                "input": payload,
            }
        )

    reserved = _call_producer(
        "reserve",
        {
            "kind": "artifact",
            "namespace": "scratch",
            "lifetime": producer.ARTIFACT_LIFETIME,
            "recovery": {"allocation": "opaque"},
        },
    )
    assert reserved.get("ok"), reserved
    assert _call_producer("begin", {"token": reserved["token"]}).get("ok")
    artifact_identity = {"immutable_id": "primary-crash-1856", "daemon": "opaque"}
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda ref: {
            "available": True,
            "exists": True,
            "producer_verification": {
                "version": 1,
                "subject": ref,
                "identity": copy.deepcopy(artifact_identity),
                "allocation_finished": True,
                "work_settled": True,
                "retention": {
                    "class": "disposable-scratch",
                    "cleanup": "explicit-owner-pass",
                },
            },
        },
    )
    bound = _call_producer(
        "bind",
        {"token": reserved["token"], "identity": artifact_identity},
    )
    assert bound.get("ok"), bound
    assert _call_producer("retain", {"token": bound["token"]}).get("ok")

    real_discharge = tpp.discharge_retired_receipt
    injected = {"fired": False}

    def fail_primary_discharge(path: Path) -> None:
        if not injected["fired"] and path == env["h_yaml"]:
            injected["fired"] = True
            raise RuntimeError("injected crash before primary receipt discharge")
        real_discharge(path)

    monkeypatch.setattr(tpp, "discharge_retired_receipt", fail_primary_discharge)
    monkeypatch.setattr(cli, "sweep_managed_worktrees", reap_cli.sweep_managed_worktrees)
    args = argparse.Namespace(
        worktree_id=env["harness_id"],
        session_id=None,
        owner="agent-dispatch",
        policy=tc.DISPATCH_ATTEMPT_POLICY,
        reservation_key="res-1856",
        creation_nonce=None,
        remove=True,
    )
    assert cli.cmd_conclude_disposable(args) == 1
    assert "injected crash before primary receipt discharge" in json.loads(
        capfd.readouterr().out
    )["error"]
    assert not env["k_yaml"].exists()
    assert env["h_yaml"].exists()
    assert tracking.load_record(env["h_yaml"]).status == "archived"
    primary_receipt = tpp.receipt_path(env["h_yaml"])
    assert primary_receipt.exists()
    saved_primary_receipt = primary_receipt.read_bytes()

    # Fail-closed check: if a sibling receipt still existed, discharge must
    # refuse to unlink the primary receipt and GC must stay blocked.
    sibling_receipt = tpp.receipt_path(env["k_yaml"])
    sibling_receipt.write_text("{}", encoding="utf-8")
    real_discharge(env["h_yaml"])
    assert primary_receipt.exists()
    assert tpp.gc_preservation_reason(env["h_yaml"]) == "terminal-pair-sibling-gc-pending"
    sibling_receipt.unlink()

    # Recovery path 1: managed sweep while artifact is still retained discharges
    # the leftover primary receipt while keeping the archived primary YAML.
    assert tpp.gc_preservation_reason(env["h_yaml"]) is None
    sweep_retained = reap_cli.sweep_managed_worktrees(
        min_idle_secs=0,
        config=env["h_config"],
        tracking_path=env["h_yaml"].parent,
        worktree_ids={env["harness_id"]},
    )
    assert sweep_retained["skipped"] == [], sweep_retained
    assert env["h_yaml"].exists()
    assert not primary_receipt.exists()

    # Recovery path 2: even if the leftover primary receipt is still present
    # when the last artifact closes, a subsequent managed sweep removes both
    # the leftover primary receipt and the archived primary YAML cleanly.
    primary_receipt.write_bytes(saved_primary_receipt)
    monkeypatch.setattr(
        claim_providers,
        "resolve_claim_status",
        lambda ref: {
            "available": True,
            "exists": False,
            "producer_verification": {
                "version": 1,
                "subject": ref,
                "absent": True,
            },
        },
    )
    closed = _call_producer("close", {"token": bound["token"]})
    assert closed.get("ok") and closed["phase"] == "closed", closed
    sweep_closed = reap_cli.sweep_managed_worktrees(
        min_idle_secs=0,
        config=env["h_config"],
        tracking_path=env["h_yaml"].parent,
        worktree_ids={env["harness_id"]},
    )
    assert sweep_closed["skipped"] == [], sweep_closed
    assert any(entry.get("id") == env["harness_id"] for entry in sweep_closed["removed"]), sweep_closed
    assert not env["h_yaml"].exists()
    assert not primary_receipt.exists()

