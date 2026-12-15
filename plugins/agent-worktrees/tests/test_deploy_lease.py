"""Focused tests for ``agent-worktrees deploy-lease`` CLI, claims, and finalize gating."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    claims_cli,
    claims_owner,
    claims_rank,
    config as cfg,
    deploy_lease,
    finalize_obligations,
    tracking,
    worktree_identity,
)
from plugin_resolve import (
    PROMOTED_LEASE_FILE_NAME,
    PROMOTED_OVERRIDE_FILE_NAME,
    read_promoted_footprint_lease,
    resolve_promoted_marketplace_override,
)


def _make_footprint(root: Path, *, commit: str = "a" * 40, include_apps_and_wheels: bool = True) -> Path:
    mp = root / "marketplace"
    (mp / ".github" / "plugin").mkdir(parents=True)
    (mp / "plugins" / "agent-worktrees").mkdir(parents=True)
    (mp / "plugins" / "agent-worktrees" / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees"}), encoding="utf-8",
    )
    (mp / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}],
        }),
        encoding="utf-8",
    )
    manifest: dict[str, Any] = {
        "schema": "copilot-extensions.promoted-footprint",
        "version": 1,
        "kind": "local-promotion",
        "source_commit": commit,
        "source_tree": "b" * 40,
        "apps": ["agent-worktrees"],
        "marketplace_dir": "marketplace",
    }
    if include_apps_and_wheels:
        (root / "apps" / "agent-worktrees").mkdir(parents=True)
        (root / "wheels").mkdir(parents=True)
        manifest["wheels_dir"] = "wheels"
    (root / "promoted-footprint.json").write_text(json.dumps(manifest), encoding="utf-8")
    return root


def _setup_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, Path]:
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    wt_a_dir = tmp_path / "wt-a"
    wt_b_dir = tmp_path / "wt-b"
    wt_a_dir.mkdir()
    wt_b_dir.mkdir()

    rec_a = tracking.WorktreeRecord(
        worktree_id="wt-a",
        branch="worktree/wt-a",
        worktree_path=str(wt_a_dir),
        repo="demo-repo",
        machine="host-a",
        platform="linux",
        status="active",
        started_at="2026-12-14T00:00:00Z",
        last_resumed_at="2026-12-14T00:00:00Z",
        resume_count=0,
        title="wt-a",
        completed_at=None,
    )
    rec_b = tracking.WorktreeRecord(
        worktree_id="wt-b",
        branch="worktree/wt-b",
        worktree_path=str(wt_b_dir),
        repo="demo-repo",
        machine="host-a",
        platform="linux",
        status="active",
        started_at="2026-12-14T00:00:00Z",
        last_resumed_at="2026-12-14T00:00:00Z",
        resume_count=0,
        title="wt-b",
        completed_at=None,
    )
    path_a = tracking_dir / "wt-a.yaml"
    path_b = tracking_dir / "wt-b.yaml"
    tracking.save_record(rec_a, path_a)
    tracking.save_record(rec_b, path_b)

    monkeypatch.setattr(cfg, "load_config", lambda: object())
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tracking_dir)
    monkeypatch.setattr(
        worktree_identity,
        "_infer_worktree_id",
        lambda explicit, _cfg: explicit or "wt-a",
    )

    def fake_dispatch(verb: str, payload: dict[str, Any]) -> dict[str, Any]:
        yaml_path = Path(payload["yaml_path"])
        rec = tracking.load_record(yaml_path)
        if verb == "claim_add":
            claim = tracking.ResourceClaim(
                kind=payload["kind"],
                ref=payload["ref"],
                created_at="2026-12-14T00:00:00Z",
                state="active",
                note=payload.get("note", ""),
            )
            tracking.add_resource_claim(rec, claim, save=False)
            tracking.save_record(rec, yaml_path)
            return {"ok": True, "state": "active"}
        if verb == "claim_release":
            for c in rec.resources:
                if c.ref == payload["ref"]:
                    c.state = "released"
                    tracking.save_record(rec, yaml_path)
                    return {"ok": True, "action": "released"}
            return {"error": "not_found"}
        raise AssertionError(f"unexpected verb {verb}")

    monkeypatch.setattr(claims_cli, "_dispatch_claim", fake_dispatch)
    monkeypatch.setattr(claims_owner, "find_claim_owners", lambda *_a, **_kw: [])
    return tracking_dir, path_a, path_b


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    deploy_lease.add_parsers(sub)
    ns = parser.parse_args(["deploy-lease", *argv])
    rc = deploy_lease.cmd_deploy_lease(ns)
    out = capsys.readouterr().out.strip()
    return rc, json.loads(out)


def test_deploy_lease_lifecycle_claims_exclusivity_and_finalize_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _tracking_dir, path_a, _path_b = _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()

    standing = _make_footprint(tmp_path / "standing", commit="1" * 40)
    staging = _make_footprint(suite_root / "worktree-footprints" / "wt-a", commit="2" * 40)
    (suite_root / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint-override",
            "version": 1,
            "path": str(standing),
        }),
        encoding="utf-8",
    )

    # 1. Status with no lease shows standing fallback.
    rc, status0 = _run_cli(["status", "--suite-root", str(suite_root), "--json"], capsys)
    assert rc == 0 and status0["state"] == "none"
    assert status0["standing_fallback"]["path"] == str(standing)

    # 2. TTL > 24h is rejected.
    rc, bad_ttl = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--ttl-hours", "25", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 1 and "24h" in bad_ttl["error"]

    # 3. Acquire lease for wt-a -> writes lease, journals deploy-lease claim, blocks finalize.
    rc, acq = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--ttl-hours", "4", "--reason", "test fix", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 0 and acq["action"] == "acquired"
    lease_id = acq["lease"]["lease_id"]
    assert (suite_root / PROMOTED_LEASE_FILE_NAME).is_file()
    resolved = resolve_promoted_marketplace_override(root=suite_root, env={})
    assert resolved is not None and resolved.footprint_root == staging.resolve()

    rec_a = tracking.load_record(path_a)
    assert any(c.kind == "deploy-lease" and c.ref == f"deploy-lease:{lease_id}" and c.is_unsettled for c in rec_a.resources)
    assert "deploy-lease" in claims_rank.DEFAULT_PECKING_ORDER

    errors: list[str] = []
    assert finalize_obligations.assert_obligations_settled(
        rec_a, "wt-a", abandon=False, emit_error=errors.append, emit_warning=lambda _m: None,
        format_ref=tracking.format_claim_ref,
    ) is False
    gate_stdout = capsys.readouterr().out
    assert "deploy-lease" in gate_stdout and lease_id in gate_stdout
    assert errors

    # 4. Different worktree wt-b cannot hijack active lease without --force.
    rc, conflict = _run_cli(
        ["acquire", "--worktree", "wt-b", "--staging-dir", str(staging), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 1 and "already held" in conflict["error"]

    # 5. Renew by wt-a succeeds and preserves lease_id.
    rc, ren = _run_cli(
        ["renew", "--worktree", "wt-a", "--ttl-hours", "6", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 0 and ren["lease"]["lease_id"] == lease_id
    assert ren["lease"].get("renewed_at") is not None

    # 6. Release by wt-a removes lease, settles claim, unblocks finalize, leaves standing intact, prunes staging.
    rc, rel = _run_cli(
        ["release", "--worktree", "wt-a", "--prune-staging", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 0 and rel["lease_removed"] is True
    assert rel["staging_prune"]["pruned"] is True
    assert not staging.exists()
    assert read_promoted_footprint_lease(suite_root) is None
    assert (suite_root / PROMOTED_OVERRIDE_FILE_NAME).is_file()

    resolved_after = resolve_promoted_marketplace_override(root=suite_root, env={})
    assert resolved_after is not None and resolved_after.footprint_root == standing.resolve()

    rec_a_after = tracking.load_record(path_a)
    errors_after: list[str] = []
    assert finalize_obligations.assert_obligations_settled(
        rec_a_after, "wt-a", abandon=False, emit_error=errors_after.append, emit_warning=lambda _m: None,
        format_ref=tracking.format_claim_ref,
    ) is True


def test_deploy_lease_rolls_back_lease_file_if_claim_journaling_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    staging = _make_footprint(suite_root / "worktree-footprints" / "wt-a")

    monkeypatch.setattr(
        claims_cli,
        "_dispatch_claim",
        lambda *_a, **_kw: {"error": "frozen", "message": "worktree frozen"},
    )
    rc, res = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 1 and "frozen" in res["error"]
    assert not (suite_root / PROMOTED_LEASE_FILE_NAME).exists()


def test_safe_prune_refuses_directory_outside_worktree_footprints(tmp_path: Path) -> None:
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    outside = _make_footprint(tmp_path / "keep-me")
    res = deploy_lease._safe_prune_staging_dir(outside, suite_root)
    assert res["pruned"] is False
    assert res["reason"] == "outside_worktree_footprints_root"
    assert outside.is_dir()


def test_deploy_lease_dry_run_project_routing_handoff_and_prune_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import project_routing
    from plugin_resolve import write_promoted_footprint_lease

    # Project routing: status & help are project-independent; mutations resolve project.
    assert project_routing._is_no_project_invocation(["deploy-lease"]) is True
    assert project_routing._is_no_project_invocation(["deploy-lease", "status", "--json"]) is True
    assert project_routing._is_no_project_invocation(["deploy-lease", "acquire", "--help"]) is True
    assert project_routing._is_no_project_invocation(["deploy-lease", "acquire", "--promote"]) is False
    assert project_routing._is_no_project_invocation(["deploy-lease", "renew"]) is False
    assert project_routing._is_no_project_invocation(["deploy-lease", "release"]) is False

    _tracking_dir, path_a, path_b = _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    staging = _make_footprint(suite_root / "worktree-footprints" / "wt-a", commit="2" * 40)

    # Dry-run acquire does not create lease file or claim.
    rc, plan_acq = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--dry-run", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 0 and plan_acq["dry_run"] is True
    assert not (suite_root / PROMOTED_LEASE_FILE_NAME).exists()

    # Acquire real lease for wt-a.
    rc, acq = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--ttl-hours", "4", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 0
    lease_a_id = acq["lease"]["lease_id"]

    # Forced renew by wt-b that fails claim journaling MUST restore wt-a's exact lease AND preserve wt-a's claim.
    real_dispatch = claims_cli._dispatch_claim
    displaced_calls: list[str] = []

    def _record_displaced(prior: Any) -> list[str]:
        displaced_calls.append(prior.lease_id)
        return [f"deploy-lease:{prior.lease_id}"]

    monkeypatch.setattr(deploy_lease, "_best_effort_release_displaced_claim", _record_displaced)
    monkeypatch.setattr(
        claims_cli,
        "_dispatch_claim",
        lambda verb, payload: {"error": "frozen", "message": "wt-b frozen"} if payload.get("worktree_id") == "wt-b" else real_dispatch(verb, payload),
    )
    rc, fail_ren = _run_cli(
        ["renew", "--worktree", "wt-b", "--force", "--ttl-hours", "2", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 1 and "wt-b frozen" in fail_ren["error"]
    assert displaced_calls == []  # wt-a's claim was NOT settled before wt-b's claim succeeded
    restored = read_promoted_footprint_lease(suite_root)
    assert restored is not None and restored.lease_id == lease_a_id and restored.worktree_id == "wt-a"

    # Forced renew by wt-b succeeding mints a new lease_id and settles wt-a's claim afterward.
    monkeypatch.setattr(claims_cli, "_dispatch_claim", real_dispatch)
    rc, ok_ren = _run_cli(
        ["renew", "--worktree", "wt-b", "--force", "--ttl-hours", "2", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 0 and ok_ren["lease"]["lease_id"] != lease_a_id
    assert displaced_calls == [lease_a_id]
    assert any(c.ref == f"deploy-lease:{ok_ren['lease']['lease_id']}" and c.is_unsettled for c in tracking.load_record(path_b).resources)

    # Dry-run release leaves lease intact.
    rc, plan_rel = _run_cli(
        ["release", "--worktree", "wt-b", "--prune-staging", "-n", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 0 and plan_rel["dry_run"] is True
    assert (suite_root / PROMOTED_LEASE_FILE_NAME).is_file()

    # Pruning refuses when staging is actively leased (reacquired) or when liveness modules are unavailable.
    prune_active = deploy_lease._safe_prune_staging_dir(staging, suite_root)
    assert prune_active["pruned"] is False and prune_active["reason"] == "reacquired_by_active_lease"

    monkeypatch.setattr(deploy_lease, "_load_footprint_liveness_modules", lambda: None)
    prune_unavail = deploy_lease._safe_prune_staging_dir(staging, suite_root)
    assert prune_unavail["pruned"] is False and prune_unavail["reason"] == "liveness_protection_unavailable"

    # Revision-guarded rollback does NOT overwrite a newer lease written by another caller.
    newer = write_promoted_footprint_lease(
        path=staging, owner_ref="host-a/demo-repo/wt-a", worktree_id="wt-a", ttl_seconds=600.0, root=suite_root,
    )
    stale_published = read_promoted_footprint_lease(suite_root)
    assert stale_published is not None
    write_promoted_footprint_lease(
        path=staging, owner_ref="host-a/demo-repo/wt-b", worktree_id="wt-b", ttl_seconds=900.0, root=suite_root,
    )
    latest = read_promoted_footprint_lease(suite_root)
    assert latest is not None and latest != stale_published
    deploy_lease._rollback_lease_write(suite_root, published=stale_published, prior=None)
    assert read_promoted_footprint_lease(suite_root) == latest
    assert newer.lease_id != ""
    assert path_a.is_file()


def test_standing_override_protection_nested_prune_windows_argv_and_interleaving(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import _deploy_lease_ops as ops
    from plugin_resolve import write_promoted_footprint_lease

    # 1. Windows CommandLineToArgvW parsing strips outer quotes on executable & args cleanly.
    parsed = ops.split_command_line(
        '"C:\\Program Files\\Suite\\suite.exe" update --flag "value with spaces" "a \\"quoted\\" arg"',
        windows=True,
    )
    assert parsed == [
        "C:\\Program Files\\Suite\\suite.exe",
        "update",
        "--flag",
        "value with spaces",
        'a "quoted" arg',
    ]

    _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    standing = _make_footprint(suite_root / "worktree-footprints" / "standing-slot", commit="1" * 40)
    other = _make_footprint(suite_root / "worktree-footprints" / "other-slot", commit="2" * 40)
    nested = _make_footprint(suite_root / "worktree-footprints" / "group" / "nested-wt", commit="3" * 40)
    (suite_root / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": "copilot-extensions.promoted-footprint-override", "version": 1, "path": str(standing)}),
        encoding="utf-8",
    )

    # 2. Acquire refuses --staging-dir resolving to the standing override.
    rc, err_same = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(standing), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 1 and "standing override" in err_same["error"]

    # 3. Pruning refuses standing override even when a newer active lease points elsewhere.
    write_promoted_footprint_lease(
        path=other, owner_ref="host-a/demo-repo/wt-b", worktree_id="wt-b", ttl_seconds=600.0, root=suite_root,
    )
    prune_standing = deploy_lease._safe_prune_staging_dir(standing, suite_root)
    assert prune_standing["pruned"] is False and prune_standing["reason"] == "selected_as_standing_override"
    assert standing.is_dir()

    # 4. Pruning refuses nested staging directories below worktree-footprints/.
    prune_nested = deploy_lease._safe_prune_staging_dir(nested, suite_root)
    assert prune_nested["pruned"] is False and prune_nested["reason"] == "nested_staging_path_unsupported"
    assert nested.is_dir()

    # 5. Interleaving: if staging disappears before acquire enters promoted_lease_lock,
    #    acquire fails cleanly and never publishes a dangling lease.
    vanish = _make_footprint(suite_root / "worktree-footprints" / "vanish-slot", commit="4" * 40)
    assert deploy_lease._safe_prune_staging_dir(vanish, suite_root)["pruned"] is True
    rc_vanish, res_vanish = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(vanish), "--force", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_vanish == 1 and "does not exist" in res_vanish["error"]
    current = read_promoted_footprint_lease(suite_root)
    assert current is not None and current.path.resolve() == other.resolve()

    # 6. Marketplace-only footprint (missing wheels_dir / apps/) MUST be rejected before acquisition.
    mp_only = _make_footprint(
        suite_root / "worktree-footprints" / "mp-only", commit="5" * 40, include_apps_and_wheels=False,
    )
    rc_mp, res_mp = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(mp_only), "--force", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_mp == 1 and "wheels_dir" in res_mp["error"]

    # 7. Pruning refuses a staging directory containing a selected descendant footprint (standing/lease/env).
    parent_slot = suite_root / "worktree-footprints" / "parent-slot"
    descendant_standing = _make_footprint(parent_slot / "nested-standing", commit="6" * 40)
    (suite_root / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": "copilot-extensions.promoted-footprint-override", "version": 1, "path": str(descendant_standing)}),
        encoding="utf-8",
    )
    prune_desc = deploy_lease._safe_prune_staging_dir(parent_slot, suite_root)
    assert prune_desc["pruned"] is False and prune_desc["reason"] == "selected_as_standing_override"
    assert descendant_standing.is_dir()


def test_post_journal_recheck_strict_release_isolated_promote_and_overlay_retirement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import promoted_footprint_overlay as pfo
    from plugin_resolve import write_promoted_footprint_lease

    _tracking_dir, path_a, _path_b = _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    staging = _make_footprint(suite_root / "worktree-footprints" / "wt-a", commit="1" * 40)

    # 1. Post-journal ownership recheck: if lease is removed/replaced before claim_add finishes,
    #    acquire MUST settle its own obsolete claim and fail cleanly (never leaving a stranding claim).
    real_dispatch = claims_cli._dispatch_claim

    def _race_release_during_journal(verb: str, payload: dict[str, Any]) -> dict[str, Any]:
        res = real_dispatch(verb, payload)
        if verb == "claim_add":
            (suite_root / PROMOTED_LEASE_FILE_NAME).unlink(missing_ok=True)
        return res

    monkeypatch.setattr(claims_cli, "_dispatch_claim", _race_release_during_journal)
    rc_race, res_race = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_race == 1 and "released or superseded" in res_race["error"]
    assert all(not c.is_unsettled for c in tracking.load_record(path_a).resources)

    # 2. Strict claim-release error: if claim_release returns rejected (busy record), release MUST fail.
    monkeypatch.setattr(claims_cli, "_dispatch_claim", real_dispatch)
    rc_ok, _ = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_ok == 0
    monkeypatch.setattr(
        claims_cli,
        "_dispatch_claim",
        lambda verb, payload: {"error": "rejected", "message": "owner worktree is busy"} if verb == "claim_release" else real_dispatch(verb, payload),
    )
    rc_busy, res_busy = _run_cli(
        ["release", "--worktree", "wt-a", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_busy == 1 and "owner worktree is busy" in res_busy["error"]
    monkeypatch.setattr(claims_cli, "_dispatch_claim", real_dispatch)

    # 3. Isolated promote build: while wt-b runs --promote into a fresh slot, wt-a acquires
    #    a lease first -> wt-b's admission is rejected and wt-a's footprint is NEVER touched!
    (staging / "incumbent-marker.txt").write_text("wt-a-intact\n", encoding="utf-8")
    fake_src = tmp_path / "src-ce"
    (fake_src / "tools").mkdir(parents=True)
    (fake_src / "tools" / "local_promoted_footprint.py").write_text("# fake\n", encoding="utf-8")
    fresh_slot = suite_root / "worktree-footprints" / "wt-b-fresh"

    def _sim_promote(**kwargs: Any) -> dict[str, Any]:
        build_target: Path = kwargs["staging_dir"]
        assert build_target != staging and build_target != fresh_slot  # isolated per-attempt sibling!
        _make_footprint(build_target, commit="9" * 40)
        # Simulate wt-a winning the lease while wt-b's build was in progress.
        write_promoted_footprint_lease(
            path=staging, owner_ref="host-a/demo-repo/wt-a", worktree_id="wt-a", ttl_seconds=600.0, root=suite_root,
        )
        return {"action": "promoted"}

    monkeypatch.setattr(deploy_lease, "_run_local_promotion", _sim_promote)
    rc_clobber, res_clobber = _run_cli(
        [
            "acquire", "--worktree", "wt-b", "--staging-dir", str(fresh_slot),
            "--source-checkout", str(fake_src), "--commit", "9" * 40,
            "--suite-root", str(suite_root), "--json",
        ],
        capsys,
    )
    assert rc_clobber == 1 and "already held" in res_clobber["error"]
    assert not fresh_slot.exists()
    assert (staging / "incumbent-marker.txt").read_text(encoding="utf-8") == "wt-a-intact\n"

    # 4. Overlay retirement on lease expiry/release with no standing override:
    #    promoted_acquisition_contexts() retires ledger-owned settings.local.json before acquisition.
    checkout = tmp_path / "managed-checkout"
    settings_local = checkout / ".github" / "copilot" / "settings.local.json"
    settings_local.parent.mkdir(parents=True)
    settings_local.write_text(json.dumps({"customKey": "keep-me"}), encoding="utf-8")

    monkeypatch.setattr(pfo, "default_suite_root", lambda: suite_root)
    monkeypatch.setattr(
        "plugin_resolve.promoted_override.default_override_root", lambda: suite_root,
    )
    # Stamp overlay while wt-a lease is active.
    sync_active = pfo.sync_checkout_overlay(checkout, suite_root=suite_root, ensure_trust=False)
    assert sync_active["action"] == "stamped"
    stamped = json.loads(settings_local.read_text(encoding="utf-8"))
    assert "copilot-extensions" in stamped["extraKnownMarketplaces"]
    assert stamped["customKey"] == "keep-me"

    # Remove lease (no standing override) -> promoted_acquisition_contexts MUST retire the ledger-owned overlay!
    (suite_root / PROMOTED_LEASE_FILE_NAME).unlink()
    with pfo.promoted_acquisition_contexts([checkout], fallback_resolver=lambda: None) as ctx_map:
        assert ctx_map == {}
    retired = json.loads(settings_local.read_text(encoding="utf-8"))
    assert "extraKnownMarketplaces" not in retired
    assert retired["customKey"] == "keep-me"

    # 5. User-global None context ALSO retires fallback_resolver()'s ledger-owned overlay after lease removal.
    fallback_checkout = tmp_path / "fallback-checkout"
    fb_settings = fallback_checkout / ".github" / "copilot" / "settings.local.json"
    fb_settings.parent.mkdir(parents=True)
    fb_settings.write_text(json.dumps({"operatorFlag": True}), encoding="utf-8")
    write_promoted_footprint_lease(
        path=staging, owner_ref="host-a/demo-repo/wt-a", worktree_id="wt-a", ttl_seconds=600.0, root=suite_root,
    )
    assert pfo.sync_checkout_overlay(fallback_checkout, suite_root=suite_root, ensure_trust=False)["action"] == "stamped"
    (suite_root / PROMOTED_LEASE_FILE_NAME).unlink()
    with pfo.promoted_acquisition_contexts([None], fallback_resolver=lambda: fallback_checkout) as ctx_map2:
        assert ctx_map2 == {}
    fb_retired = json.loads(fb_settings.read_text(encoding="utf-8"))
    assert "extraKnownMarketplaces" not in fb_retired
    assert fb_retired["operatorFlag"] is True


def test_safe_replace_rollback_directory_and_mixed_version_update_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sys
    from agent_worktrees import _deploy_lease_ops as ops, promoted_footprint_overlay as pfo
    from plugin_resolve import PROMOTED_OVERRIDE_ENV

    _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    staging = _make_footprint(suite_root / "worktree-footprints" / "wt-a", commit="1" * 40)
    (staging / "version-marker.txt").write_text("commit-A\n", encoding="utf-8")

    # 1. publish_staged_build NEVER overwrites any existing directory (unrelated or prior footprint)
    #    and refuses source-checkout overlap.
    unrelated = tmp_path / "unrelated-dir"
    unrelated.mkdir()
    (unrelated / "keep.txt").write_text("user-data\n", encoding="utf-8")
    candidate = _make_footprint(tmp_path / "candidate-build", commit="2" * 40)
    with pytest.raises(RuntimeError, match="already exists"):
        ops.publish_staged_build(candidate, unrelated)
    assert (unrelated / "keep.txt").read_text(encoding="utf-8") == "user-data\n"
    with pytest.raises(RuntimeError, match="already exists"):
        ops.publish_staged_build(candidate, staging)
    assert (staging / "version-marker.txt").read_text(encoding="utf-8") == "commit-A\n"
    with pytest.raises(RuntimeError, match="overlaps source checkout"):
        ops.publish_staged_build(candidate, tmp_path / "src-checkout" / "sub", source_checkout=tmp_path / "src-checkout")

    # 2. Re-promoting without --staging-dir allocates a fresh immutable slot; if claim_add fails,
    #    rollback restores commit-A's lease JSON pointing at commit-A's untouched directory!
    rc_a, acq_a = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_a == 0
    lease_a_id = acq_a["lease"]["lease_id"]

    fake_src = tmp_path / "src-ce"
    (fake_src / "tools").mkdir(parents=True)
    (fake_src / "tools" / "local_promoted_footprint.py").write_text("# fake\n", encoding="utf-8")

    def _build_b(**kwargs: Any) -> dict[str, Any]:
        bdir: Path = kwargs["staging_dir"]
        _make_footprint(bdir, commit="2" * 40)
        (bdir / "version-marker.txt").write_text("commit-B\n", encoding="utf-8")
        return {"action": "promoted"}

    monkeypatch.setattr(deploy_lease, "_run_local_promotion", _build_b)
    real_dispatch = claims_cli._dispatch_claim
    monkeypatch.setattr(
        claims_cli,
        "_dispatch_claim",
        lambda verb, payload: {"error": "frozen", "message": "journal rejected"} if verb == "claim_add" else real_dispatch(verb, payload),
    )
    rc_rb, res_rb = _run_cli(
        [
            "acquire", "--worktree", "wt-a",
            "--source-checkout", str(fake_src), "--commit", "2" * 40,
            "--suite-root", str(suite_root), "--json",
        ],
        capsys,
    )
    assert rc_rb == 1 and "journal rejected" in res_rb["error"]
    assert (staging / "version-marker.txt").read_text(encoding="utf-8") == "commit-A\n"
    after_rb = read_promoted_footprint_lease(suite_root)
    assert after_rb is not None and after_rb.lease_id == lease_a_id and after_rb.path.resolve() == staging.resolve()

    # 3. Mixed-version Manager + live overlay env + stale-lease rejection + spaced basename + --commit guard:
    monkeypatch.setattr(claims_cli, "_dispatch_claim", real_dispatch)
    env_dump = tmp_path / "seen-env.txt"
    seen_overlay_envs: list[str | None] = []

    def _record_overlay(**kw: Any) -> dict[str, Any]:
        seen_overlay_envs.append((kw.get("env") or {}).get(PROMOTED_OVERRIDE_ENV))
        return {"override_active": False, "marketplace_dir": None, "processed": 0, "changed": 0, "errors": []}

    monkeypatch.setattr(pfo, "refresh_managed_overlays", _record_overlay)
    cmd_str = f'"{sys.executable}" -c "import os; open({str(env_dump)!r}, \'w\').write(os.environ.get({PROMOTED_OVERRIDE_ENV!r}, \'\'))"'
    active_lease = read_promoted_footprint_lease(suite_root)
    assert active_lease is not None
    res_upd = ops.run_update_and_overlays(
        update_cmd=cmd_str, suite_root=suite_root, refresh_overlays=True, expected_lease=active_lease,
    )
    assert res_upd["update"]["returncode"] == 0
    assert Path(env_dump.read_text(encoding="utf-8")).resolve() == staging.resolve()
    # Overlay refresh uses live suite_root state without pinning a cached env override.
    assert seen_overlay_envs[-1] is None

    # Stale lease revision before update MUST fail instead of forcing the superseded path.
    from plugin_resolve import write_promoted_footprint_lease
    other_slot = _make_footprint(suite_root / "worktree-footprints" / "wt-a-v2", commit="3" * 40)
    write_promoted_footprint_lease(
        path=other_slot, owner_ref="host-a/demo-repo/wt-a", worktree_id="wt-a",
        ttl_seconds=600.0, root=suite_root, lease_id=active_lease.lease_id, acquired_at=active_lease.acquired_at,
    )
    with pytest.raises(RuntimeError, match="superseded or expired"):
        ops.run_update_and_overlays(
            update_cmd=cmd_str, suite_root=suite_root, refresh_overlays=False, expected_lease=active_lease,
        )

    # Same-ID newer revision during post-journal recheck MUST keep the shared claim active while failing the stale caller.
    with pytest.raises(deploy_lease.DeployLeaseError, match="newer revision"):
        deploy_lease._confirm_lease_still_owned_after_journal(
            suite_root, wt_id="wt-a", rec_path=tmp_path / "tracking" / "wt-a.yaml", published=active_lease,
        )
    assert any(c.ref == f"deploy-lease:{active_lease.lease_id}" and c.is_unsettled for c in tracking.load_record(tmp_path / "tracking" / "wt-a.yaml").resources)

    # clear_override_env strips inherited env for BOTH update and overlay refresh.
    monkeypatch.setenv(PROMOTED_OVERRIDE_ENV, str(staging))
    res_clr = ops.run_update_and_overlays(
        update_cmd=cmd_str, suite_root=suite_root, refresh_overlays=True, clear_override_env=True,
    )
    assert res_clr["update"]["returncode"] == 0
    assert env_dump.read_text(encoding="utf-8") == ""
    assert seen_overlay_envs[-1] is None

    # Spaced staging basename is refused by safe_prune_staging_dir.
    spaced = _make_footprint(suite_root / "worktree-footprints" / "fix preview", commit="4" * 40)
    prune_spaced = deploy_lease._safe_prune_staging_dir(spaced, suite_root)
    assert prune_spaced["pruned"] is False and prune_spaced["reason"] == "unsafe_staging_basename_for_liveness_scan"
    assert spaced.is_dir()

    # Non-promotion --commit is rejected (both normal and --dry-run).
    for extra in ([], ["--dry-run"]):
        rc_c, res_c = _run_cli(
            ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--commit", "9" * 40, *extra, "--suite-root", str(suite_root), "--json"],
            capsys,
        )
        assert rc_c == 1 and "--commit" in res_c["error"]

