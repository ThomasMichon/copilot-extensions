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


def _make_footprint(
    root: Path,
    *,
    commit: str = "a" * 40,
    include_apps_and_wheels: bool = True,
    include_install_source: bool = True,
) -> Path:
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
    if include_install_source:
        (root / "install-source.json").write_text(
            json.dumps({"source_commit": commit, "source_tree": "b" * 40, "main_head": commit}),
            encoding="utf-8",
        )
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
    monkeypatch.setattr(claims_cli, "_require_coordination_readiness", lambda _cfg, *, json_out: None)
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

    # 6. Release by wt-a removes lease, settles claim, unblocks finalize, leaves standing & staging intact.
    rc, rel = _run_cli(
        ["release", "--worktree", "wt-a", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 0 and rel["lease_removed"] is True
    assert staging.is_dir()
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


def test_deploy_lease_dry_run_project_routing_handoff_and_readiness_gate(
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

    # Coordination readiness rejection on acquire stops all side effects with exit 3.
    def _reject_readiness(_cfg: Any, *, json_out: bool) -> int:
        if json_out:
            print(json.dumps({"error": "knowledge repo unbound", "code": "coordination_not_ready"}))
        return 3

    monkeypatch.setattr(claims_cli, "_require_coordination_readiness", _reject_readiness)
    rc_unready, res_unready = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_unready == 3 and res_unready["code"] == "coordination_not_ready"
    assert not (suite_root / PROMOTED_LEASE_FILE_NAME).exists()
    assert not tracking.load_record(path_a).resources
    monkeypatch.setattr(claims_cli, "_require_coordination_readiness", lambda _cfg, *, json_out: None)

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
    assert displaced_calls == []
    restored = read_promoted_footprint_lease(suite_root)
    assert restored is not None and restored.lease_id == lease_a_id and restored.worktree_id == "wt-a"

    # Renew & release remain available even if coordination readiness is unavailable.
    monkeypatch.setattr(claims_cli, "_require_coordination_readiness", _reject_readiness)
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
        ["release", "--worktree", "wt-b", "-n", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 0 and plan_rel["dry_run"] is True
    assert (suite_root / PROMOTED_LEASE_FILE_NAME).is_file()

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


def test_standing_override_protection_explicit_source_checkout_and_complete_footprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import _deploy_lease_ops as ops

    _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    standing = _make_footprint(suite_root / "worktree-footprints" / "standing-slot", commit="1" * 40)
    (suite_root / PROMOTED_OVERRIDE_FILE_NAME).write_text(
        json.dumps({"schema": "copilot-extensions.promoted-footprint-override", "version": 1, "path": str(standing)}),
        encoding="utf-8",
    )

    # 1. Acquire refuses --staging-dir overlapping the standing override.
    rc, err_same = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(standing), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc == 1 and "standing override" in err_same["error"]

    # 2. Invalid explicit --source-checkout MUST fail rather than falling back to worktree/cwd.
    valid_fallback = tmp_path / "valid-fallback"
    (valid_fallback / "tools").mkdir(parents=True)
    (valid_fallback / "tools" / "local_promoted_footprint.py").write_text("# valid\n", encoding="utf-8")
    invalid_explicit = tmp_path / "not-a-producer-checkout"
    invalid_explicit.mkdir()
    with pytest.raises(RuntimeError, match="Explicit --source-checkout"):
        ops.resolve_producer_checkout(str(invalid_explicit), str(valid_fallback), RuntimeError)

    # 3. Marketplace-only footprint (missing wheels_dir / apps/) MUST be rejected before acquisition.
    mp_only = _make_footprint(
        suite_root / "worktree-footprints" / "mp-only", commit="5" * 40, include_apps_and_wheels=False,
    )
    rc_mp, res_mp = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(mp_only), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_mp == 1 and "wheels_dir" in res_mp["error"]

    # 4. Non-promotion --commit is rejected (both normal and --dry-run).
    valid_slot = _make_footprint(suite_root / "worktree-footprints" / "valid-slot", commit="2" * 40)
    for extra in ([], ["--dry-run"]):
        rc_c, res_c = _run_cli(
            ["acquire", "--worktree", "wt-a", "--staging-dir", str(valid_slot), "--commit", "9" * 40, *extra, "--suite-root", str(suite_root), "--json"],
            capsys,
        )
        assert rc_c == 1 and "--commit" in res_c["error"]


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

    # 5. User-global None context retires BOTH fallback_resolver() AND distinct invocation cwd overlays.
    fallback_checkout = tmp_path / "fallback-checkout"
    fb_settings = fallback_checkout / ".github" / "copilot" / "settings.local.json"
    fb_settings.parent.mkdir(parents=True)
    fb_settings.write_text(json.dumps({"operatorFlag": True}), encoding="utf-8")
    cwd_checkout = tmp_path / "cwd-checkout"
    cwd_settings = cwd_checkout / ".github" / "copilot" / "settings.local.json"
    cwd_settings.parent.mkdir(parents=True)
    cwd_settings.write_text(json.dumps({"cwdFlag": 42}), encoding="utf-8")
    write_promoted_footprint_lease(
        path=staging, owner_ref="host-a/demo-repo/wt-a", worktree_id="wt-a", ttl_seconds=600.0, root=suite_root,
    )
    assert pfo.sync_checkout_overlay(fallback_checkout, suite_root=suite_root, ensure_trust=False)["action"] == "stamped"
    assert pfo.sync_checkout_overlay(cwd_checkout, suite_root=suite_root, ensure_trust=False)["action"] == "stamped"
    (suite_root / PROMOTED_LEASE_FILE_NAME).unlink()
    monkeypatch.chdir(cwd_checkout)
    with pfo.promoted_acquisition_contexts([None], fallback_resolver=lambda: fallback_checkout) as ctx_map2:
        assert ctx_map2 == {}
    fb_retired = json.loads(fb_settings.read_text(encoding="utf-8"))
    assert "extraKnownMarketplaces" not in fb_retired and fb_retired["operatorFlag"] is True
    cwd_retired = json.loads(cwd_settings.read_text(encoding="utf-8"))
    assert "extraKnownMarketplaces" not in cwd_retired and cwd_retired["cwdFlag"] == 42

    # 6. Generic claim_release refuses clearing an active deploy-lease claim while its lease file is active.
    from agent_worktrees import tracking_claim_write, tracking_write
    active_l = write_promoted_footprint_lease(
        path=staging, owner_ref="host-a/demo-repo/wt-a", worktree_id="wt-a", ttl_seconds=600.0, root=suite_root,
    )
    monkeypatch.setattr("plugin_resolve.promoted_lease.default_lease_root", lambda: suite_root)
    match_claim = tracking.ResourceClaim(
        kind="deploy-lease", ref=f"deploy-lease:{active_l.lease_id}", created_at="2026-12-14T00:00:00Z", state="active",
    )
    rej = tracking_claim_write._reject_active_deploy_lease_clear(match_claim)
    assert rej is not None and rej["error"] == "rejected" and "deploy-lease release" in rej["message"]
    (suite_root / PROMOTED_LEASE_FILE_NAME).unlink()
    assert tracking_claim_write._reject_active_deploy_lease_clear(match_claim) is None

    # 7. AmbiguousWriteOutcome during claim dispatch returns structured JSON error (no traceback).
    monkeypatch.setattr(
        claims_cli,
        "_dispatch_claim",
        lambda *_a, **_kw: (_ for _ in ()).throw(tracking_write.AmbiguousWriteOutcome("socket closed mid-reply")),
    )
    rc_amb, res_amb = _run_cli(
        ["acquire", "--worktree", "wt-a", "--staging-dir", str(staging), "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_amb == 1 and res_amb["ambiguous_write"] is True and "do not blindly replay" in res_amb["error"]


def test_safe_replace_rollback_directory_and_mixed_version_update_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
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

    # 3. Live overlay refresh strips inherited COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT,
    #    and same-ID newer revision during post-journal recheck preserves the shared claim.
    monkeypatch.setattr(claims_cli, "_dispatch_claim", real_dispatch)
    seen_overlay_envs: list[str | None] = []

    def _record_overlay(**kw: Any) -> dict[str, Any]:
        seen_overlay_envs.append((kw.get("env") or {}).get(PROMOTED_OVERRIDE_ENV))
        return {"override_active": False, "marketplace_dir": None, "processed": 0, "changed": 0, "errors": []}

    monkeypatch.setattr(pfo, "refresh_managed_overlays", _record_overlay)
    monkeypatch.setenv(PROMOTED_OVERRIDE_ENV, str(staging))
    ops.refresh_overlays_for_suite(suite_root)
    assert seen_overlay_envs[-1] is None

    active_lease = read_promoted_footprint_lease(suite_root)
    assert active_lease is not None
    from plugin_resolve import write_promoted_footprint_lease
    other_slot = _make_footprint(suite_root / "worktree-footprints" / "wt-a-v2", commit="3" * 40)
    write_promoted_footprint_lease(
        path=other_slot, owner_ref="host-a/demo-repo/wt-a", worktree_id="wt-a",
        ttl_seconds=600.0, root=suite_root, lease_id=active_lease.lease_id, acquired_at=active_lease.acquired_at,
    )
    with pytest.raises(deploy_lease.DeployLeaseError, match="newer revision"):
        deploy_lease._confirm_lease_still_owned_after_journal(
            suite_root, wt_id="wt-a", rec_path=tmp_path / "tracking" / "wt-a.yaml", published=active_lease,
        )
    assert any(c.ref == f"deploy-lease:{active_lease.lease_id}" and c.is_unsettled for c in tracking.load_record(tmp_path / "tracking" / "wt-a.yaml").resources)


def test_deploy_lease_rejects_release_pipeline_checkout_without_promoted_manifest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    pipeline_only = tmp_path / "release-checkout"
    (pipeline_only / ".github" / "plugin").mkdir(parents=True)
    (pipeline_only / ".github" / "release-pipeline-state.json").write_text(
        json.dumps({"last_promotion": {"dev_head": "a" * 40}}),
        encoding="utf-8",
    )
    (pipeline_only / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "copilot-extensions",
            "plugins": [{"name": "agent-worktrees", "source": "./plugins/agent-worktrees"}],
        }),
        encoding="utf-8",
    )
    (pipeline_only / "plugins" / "agent-worktrees").mkdir(parents=True)
    (pipeline_only / "plugins" / "agent-worktrees" / "plugin.json").write_text(
        json.dumps({"name": "agent-worktrees"}), encoding="utf-8",
    )

    rc, res = _run_cli(
        [
            "acquire",
            "--worktree",
            "wt-a",
            "--staging-dir",
            str(pipeline_only),
            "--suite-root",
            str(suite_root),
            "--json",
        ],
        capsys,
    )
    assert rc == 1
    assert "promoted-footprint.json" in res["error"]
    assert read_promoted_footprint_lease(suite_root) is None


def test_deploy_lease_rejects_missing_or_mismatched_install_source_on_acquire_and_renew(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()

    missing_is = _make_footprint(
        suite_root / "worktree-footprints" / "wt-missing",
        commit="1" * 40,
        include_install_source=False,
    )
    rc, res = _run_cli(
        [
            "acquire", "--worktree", "wt-a",
            "--staging-dir", str(missing_is),
            "--suite-root", str(suite_root), "--json",
        ],
        capsys,
    )
    assert rc == 1 and "install-source.json" in res["error"]
    assert read_promoted_footprint_lease(suite_root) is None

    valid_fp = _make_footprint(suite_root / "worktree-footprints" / "wt-valid", commit="2" * 40)
    rc_ok, _ = _run_cli(
        [
            "acquire", "--worktree", "wt-a",
            "--staging-dir", str(valid_fp),
            "--suite-root", str(suite_root), "--json",
        ],
        capsys,
    )
    assert rc_ok == 0

    # Corrupt install-source.json commit binding -> renew must reject.
    (valid_fp / "install-source.json").write_text(
        json.dumps({"source_commit": "f" * 40, "source_tree": "b" * 40}),
        encoding="utf-8",
    )
    rc_bad, res_bad = _run_cli(
        ["renew", "--worktree", "wt-a", "--ttl-hours", "2", "--suite-root", str(suite_root), "--json"],
        capsys,
    )
    assert rc_bad == 1 and "install-source.json" in res_bad["error"]


def test_borrowed_update_participant_preserves_live_promoted_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from types import SimpleNamespace
    import update_driver
    from agent_worktrees import update_cli, update_driver_cli
    from plugin_resolve import PROMOTED_OVERRIDE_ENV

    class _DummyCustody:
        request_id = "req-1"
        root = tmp_path

        def __enter__(self) -> _DummyCustody:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def assert_owned(self) -> None:
            return None

    observed: list[str | None] = []

    def _record_cmd_update(_args: argparse.Namespace) -> int:
        observed.append(os.environ.get(PROMOTED_OVERRIDE_ENV))
        return 0

    def _run_with_spec_context(spec_ctx: tuple[tuple[str, str], ...]) -> str | None:
        fake_req = SimpleNamespace(
            state="running",
            spec=SimpleNamespace(backend="manager", source="", context=spec_ctx, cwd=str(tmp_path)),
        )
        monkeypatch.setattr(update_driver, "participant_environment", lambda: {})
        monkeypatch.setattr(update_driver, "borrowed_custody", lambda: _DummyCustody())
        monkeypatch.setattr(update_driver, "status", lambda _rid, root=None: fake_req)
        monkeypatch.setattr(update_driver_cli, "_borrowed_automatic_refusal", lambda _req: None)
        monkeypatch.setattr(update_driver_cli, "_current_authority", lambda *_a, **_kw: SimpleNamespace(configured=False))
        monkeypatch.setattr(update_cli, "cmd_update", _record_cmd_update)
        ns = argparse.Namespace(
            auth_report=False, recovery_status=False, recover_after_restart=False,
            recover_for_repair=False, request_status=None, json=False, detach=False,
        )
        assert update_driver_cli.cmd_update_request(ns) == 0
        return observed[-1]

    live_path = str(tmp_path / "leased-fp")
    explicit_path = str(tmp_path / "explicit-fp")
    monkeypatch.setenv(PROMOTED_OVERRIDE_ENV, live_path)
    # Absent from queued request.spec.context -> live execution-time override is preserved.
    assert _run_with_spec_context(()) == live_path
    # Present in queued request.spec.context -> explicit submission-time context wins.
    assert _run_with_spec_context(((PROMOTED_OVERRIDE_ENV, explicit_path),)) == explicit_path


def test_rollback_does_not_restore_predecessor_lease_whose_claim_was_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugin_resolve import write_promoted_footprint_lease

    tracking_dir, _path_a, _path_b = _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    fp_a = _make_footprint(suite_root / "worktree-footprints" / "wt-a", commit="1" * 40)
    fp_b = _make_footprint(suite_root / "worktree-footprints" / "wt-b", commit="2" * 40)

    # 1. A publishes L1 and journals claim deploy-lease:L1.
    l1 = write_promoted_footprint_lease(
        path=fp_a, owner_ref="host-a/demo-repo/wt-a", worktree_id="wt-a",
        ttl_seconds=3600.0, root=suite_root,
    )
    rec_a_path = tracking_dir / "wt-a.yaml"
    rec_a = tracking.load_record(rec_a_path)
    rec_a.resources.append(tracking.ResourceClaim(kind="deploy-lease", ref=f"deploy-lease:{l1.lease_id}"))
    tracking.save_record(rec_a, rec_a_path)

    # 2. B force-publishes L2 (with prior=L1).
    l2 = write_promoted_footprint_lease(
        path=fp_b, owner_ref="host-a/demo-repo/wt-b", worktree_id="wt-b",
        ttl_seconds=3600.0, root=suite_root,
    )

    # 3. A's post-journal check sees L2 and settles L1's claim.
    with pytest.raises(deploy_lease.DeployLeaseError, match="released or superseded"):
        deploy_lease._confirm_lease_still_owned_after_journal(
            suite_root, wt_id="wt-a", rec_path=rec_a_path, published=l1,
        )
    assert not any(c.ref == f"deploy-lease:{l1.lease_id}" and c.is_unsettled for c in tracking.load_record(rec_a_path).resources)

    # 4. B's journaling fails and rolls back L2 -> MUST NOT restore unclaimed L1!
    deploy_lease._rollback_lease_write(suite_root, published=l2, prior=l1)
    assert read_promoted_footprint_lease(suite_root) is None


def test_claim_release_and_settle_exclude_pre_v6_tracking_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees import resident_recovery, tracking_write

    seen_min_versions: list[tuple[str, int]] = []

    def _capture_dispatch(verb: str, _args: dict[str, Any], **kw: Any) -> dict[str, Any]:
        seen_min_versions.append((verb, int(kw["min_version"])))
        return {"ok": True}

    monkeypatch.setattr(tracking_write, "dispatch", _capture_dispatch)
    resident_recovery.dispatch_claim("claim_release", {"worktree_id": "wt-a"})
    resident_recovery.dispatch_claim("claim_settle", {"worktree_id": "wt-a"})
    assert seen_min_versions == [("claim_release", 6), ("claim_settle", 6)]

    # Verify a v5-only daemon lock is rejected by endpoint_from_rendezvous at min_version=6.
    v5_lock = {
        "tracking_write_endpoint": "127.0.0.1:44444",
        "tracking_write_token": "tok",
        "tracking_write_verbs": ["claim_release", "claim_settle"],
        "tracking_write_verb_versions": {"claim_release": 5, "claim_settle": 5},
    }
    assert tracking_write.endpoint_from_rendezvous(v5_lock, verb="claim_release", min_version=6) is None
    assert tracking_write.endpoint_from_rendezvous(v5_lock, verb="claim_settle", min_version=6) is None
    v6_lock = {
        **v5_lock,
        "tracking_write_verb_versions": {"claim_release": 6, "claim_settle": 6},
    }
    assert tracking_write.endpoint_from_rendezvous(v6_lock, verb="claim_release", min_version=6) is not None
    assert tracking_write.endpoint_from_rendezvous(v6_lock, verb="claim_settle", min_version=6) is not None


def test_deploy_lease_acquire_promote_defaults_to_governed_source_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_worktrees(tmp_path, monkeypatch)
    suite_root = tmp_path / "suite"
    suite_root.mkdir()
    src_checkout = tmp_path / "source-repo"
    (src_checkout / "tools").mkdir(parents=True)
    (src_checkout / "tools" / "local_promoted_footprint.py").write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(deploy_lease, "_resolve_git_head", lambda _p: "a" * 40)

    rc, plan = _run_cli(
        [
            "acquire",
            "--worktree", "wt-a",
            "--promote",
            "--source-checkout", str(src_checkout),
            "--dry-run",
            "--suite-root", str(suite_root),
            "--json",
        ],
        capsys,
    )
    assert rc == 0 and plan["dry_run"] is True
    cmd = plan["planned_promote_cmd"]
    assert isinstance(cmd, list)
    idx = cmd.index("--source-policy")
    assert cmd[idx + 1] == "governed"

