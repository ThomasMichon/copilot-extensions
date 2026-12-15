"""Tests for scheduled 3-slot pruning and upfront staging cleanup guards."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

_TOOLS_DIR = Path(__file__).resolve().parent
_WORKTREE_MANAGER_SRC = _TOOLS_DIR.parent / "worktree-manager" / "src"
for _entry in (str(_TOOLS_DIR), str(_WORKTREE_MANAGER_SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import _local_promoted_footprint_fs as producer_fs
import _local_promoted_footprint_liveness as producer_liveness
import _local_promoted_footprint_prune as producer_prune
import local_install_source
import local_promoted_footprint as producer
from source_preparation_process import procutil_module
import test_local_promoted_footprint as base_tests
from worktree_manager import promoted_footprint


def test_prune_local_preserves_constant_target_and_enforces_backup_quota_and_leases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _main_commit, dev_v1 = base_tests._make_repo(tmp_path)
    base_tests._install_fake_pipeline(monkeypatch)
    monkeypatch.setattr(producer_liveness, "live_process_generations", lambda *_a, **_kw: frozenset())
    output = tmp_path / "promoted"

    res1 = producer.promote_local(repo, output, commit=dev_v1, apps=("demo-app",), uv="/fake/uv")
    assert res1["action"] == "promoted"

    (repo / "plugins" / "demo-app" / "src" / "demo_app" / "__init__.py").write_text("V=2\n", encoding="utf-8")
    dev_v2 = base_tests._commit(repo, "v2")
    res2 = producer.promote_local(
        repo, output, commit=dev_v2, apps=("demo-app",), uv="/fake/uv", retain_retired_seconds=3600.0,
    )
    backup_v1 = Path(res2["previous_backup"])

    (repo / "plugins" / "demo-app" / "src" / "demo_app" / "__init__.py").write_text("V=3\n", encoding="utf-8")
    dev_v3 = base_tests._commit(repo, "v3")
    res3 = producer.promote_local(
        repo, output, commit=dev_v3, apps=("demo-app",), uv="/fake/uv", retain_retired_seconds=3600.0,
    )
    backup_v2 = Path(res3["previous_backup"])
    assert backup_v1.is_dir() and backup_v2.is_dir()

    # Protected newest backup must NOT consume the unprotected --retain-backups quota.
    rc_quota = producer.main([
        "--prune-only",
        "--output", str(output),
        "--protect-backup", str(backup_v2),
        "--retain-backups", "1",
    ])
    assert rc_quota == 0
    out_quota = json.loads(capsys.readouterr().out)
    assert backup_v2.name in out_quota["kept_backups"]
    assert backup_v1.name in out_quota["kept_backups"]
    assert backup_v1.is_dir() and backup_v2.is_dir()

    # Active shared footprint lease on backup_v1 prevents pruning even with zero grace.
    with producer_fs.hold_footprint_lease(backup_v1):
        rc_leased = producer.main([
            "--prune-only",
            "--output", str(output),
            "--protect-backup", str(backup_v2),
        ])
        assert rc_leased == 0
        out_leased = json.loads(capsys.readouterr().out)
        assert backup_v1.name in out_leased["kept_backups"]
        assert backup_v1.is_dir()

    # Seed legacy retired generations, orphaned sibling staging/backup/selector entries, and unrelated sibling.
    gen_leased = output / "generations" / "aaaaaaaaaaaa-111111111111"
    gen_stale = output / "generations" / "bbbbbbbbbbbb-222222222222"
    gen_leased.mkdir(parents=True)
    gen_stale.mkdir(parents=True)
    orphan_staging = output.parent / f".{output.name}.staging-0123456789ab"
    orphan_staging.mkdir()
    orphan_backup_stage = output.parent / f".{output.name}.backup-0123456789ab"
    orphan_backup_stage.mkdir()
    orphan_selector = output.parent / f".{output.name}.promoted-footprint.json.0123456789ab.tmp"
    orphan_selector.write_text("{}", encoding="utf-8")
    user_sibling = output.parent / f".{output.name}.staging-user-notes"
    user_sibling.mkdir()
    (user_sibling / "keep.txt").write_text("keep", encoding="utf-8")

    with producer.hold_generation_lease(output, "generations/aaaaaaaaaaaa-111111111111"):
        rc = producer.main([
            "--prune-only",
            "--output", str(output),
            "--protect-backup", str(backup_v2),
        ])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["action"] == "pruned"
        assert backup_v1.name in out["pruned_backups"]
        assert backup_v2.name in out["kept_backups"]
        assert "bbbbbbbbbbbb-222222222222" in out["pruned_generations"]
        assert "aaaaaaaaaaaa-111111111111" in out["kept_generations"]
        assert orphan_staging.name in out["pruned_staging"]
        assert orphan_backup_stage.name in out["pruned_staging"]
        assert orphan_selector.name in out["pruned_temp_files"]

    # Constant-target current footprint stays intact and valid.
    assert (output / "apps" / "demo-app").is_dir()
    assert (output / "wheels").is_dir()
    assert (output / "source").is_dir()
    assert (output / "install-source.json").is_file()
    promoted_footprint.validate_promoted_directory(output)
    assert backup_v2.is_dir() and not backup_v1.exists()
    assert (user_sibling / "keep.txt").is_file()

    # Unchanged promote_local also runs pruning and reclaims now-unleased legacy gen + orphaned staging.
    orphan_staging2 = output.parent / f".{output.name}.staging-fedcba987654"
    orphan_staging2.mkdir()
    unchanged = producer.promote_local(
        repo, output, commit=dev_v3, apps=("demo-app",), uv="/fake/uv",
        retain_retired_seconds=0.0, protect_backups=(backup_v2,), retain_backups=0,
    )
    assert unchanged["action"] == "unchanged"
    assert not gen_leased.exists()
    assert not orphan_staging2.exists()
    assert backup_v2.is_dir()

    # Malformed non-null generation_dir (including bare "source") fails closed without deleting anything.
    manifest_file = output / "promoted-footprint.json"
    saved_manifest = manifest_file.read_text(encoding="utf-8")
    preserved_gen = output / "generations" / "cccccccccccc-333333333333"
    preserved_gen.mkdir(parents=True, exist_ok=True)
    try:
        for bad_gen in ("", 17, "source", "../escape"):
            bad_doc = json.loads(saved_manifest)
            bad_doc["generation_dir"] = bad_gen
            manifest_file.write_text(json.dumps(bad_doc), encoding="utf-8")
            with pytest.raises(producer.LocalPromotionError, match="Invalid generation_dir"):
                producer.prune_local(output, retain_retired_seconds=0.0)
            assert preserved_gen.is_dir()
            assert (output / "source").is_dir()
    finally:
        manifest_file.write_text(saved_manifest, encoding="utf-8")


def test_upfront_cleanup_guard_protects_unsettled_staging_and_recovers_after_settlement_or_reboot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = base_tests._make_repo(tmp_path)
    owned_cleanup_error = procutil_module("owned_process").OwnedCleanupError
    output = tmp_path / "promoted"
    observed_staged: list[Path] = []

    def unsettled_compose(
        repository: Path, commit: str, main_head: str | None, staged_out: Path, **_kwargs: Any,
    ) -> dict[str, Any]:
        staged_out.mkdir(parents=True, mode=0o700)
        (staged_out / "source.tar").write_bytes(b"in-flight")
        observed_staged.append(staged_out)
        raise owned_cleanup_error("git child still writing")

    monkeypatch.setattr(local_install_source, "compose", unsettled_compose)
    with pytest.raises(owned_cleanup_error, match="native child cleanup"):
        producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")

    retained = observed_staged[0]
    assert retained.is_dir()
    assert producer_prune.has_staging_cleanup_guard(retained)

    # Zero-grace prune MUST NOT delete the unsettled staging directory on the same boot.
    base_tests._install_fake_pipeline(monkeypatch)
    producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    pruned_same_boot = producer.prune_local(output, retain_retired_seconds=0.0)
    assert retained.name not in pruned_same_boot["pruned_staging"]
    assert retained.is_dir()

    # Prior-boot guard recovers automatically once kernel boot_id changes.
    prior_boot_stage = output.parent / f".{output.name}.staging-001122334455"
    prior_boot_stage.mkdir()
    prior_guard = producer_prune.acquire_staging_cleanup_guard(prior_boot_stage)
    prior_guard.write_text(json.dumps({"state": "unsettled", "pid": 1, "boot_id": "old-boot-uuid"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(producer_prune, "_current_boot_id", lambda: "new-boot-uuid")
    pruned_reboot = producer.prune_local(output, retain_retired_seconds=0.0)
    assert prior_boot_stage.name in pruned_reboot["pruned_staging"]
    assert not prior_boot_stage.exists()
    assert not prior_guard.exists()

    # Settled cleanup whose remove_scratch fails transiently STILL releases guard so later prune reclaims it.
    locked_stage = output.parent / f".{output.name}.staging-aabbccddeeff"
    locked_stage.mkdir()
    producer_prune.acquire_staging_cleanup_guard(locked_stage)
    scratch_mod = procutil_module("scratch")
    monkeypatch.setattr(scratch_mod, "remove_scratch", lambda *_a, **_kw: False)
    producer._discard_staging(locked_stage, error=None)
    assert locked_stage.is_dir()
    assert not producer_prune.has_staging_cleanup_guard(locked_stage)
    pruned_unlocked = producer.prune_local(output, retain_retired_seconds=0.0)
    assert locked_stage.name in pruned_unlocked["pruned_staging"]
    assert not locked_stage.exists()

    # Multi-owner settlement: mixed success retains shared staging in both retry orders; all-settled reclaims it.
    def fail_retry(_deadline: float) -> None:
        raise OSError("still busy")

    for order in ("ok_then_fail", "fail_then_ok"):
        shared = output.parent / f".{output.name}.staging-112233445566"
        shared.mkdir(exist_ok=True)
        producer_prune.release_staging_cleanup_guard(shared)
        producer_prune.acquire_staging_cleanup_guard(shared)
        ok_owner = owned_cleanup_error(None, cleanup_retry=lambda _dl: None)
        fail_owner = owned_cleanup_error(None, cleanup_retry=fail_retry)
        setattr(ok_owner, "_retained_staging_path", shared)
        setattr(fail_owner, "_retained_staging_path", shared)
        owners = [ok_owner, fail_owner] if order == "ok_then_fail" else [fail_owner, ok_owner]
        assert producer._settle_cleanup_errors(owners) == [fail_owner]
        assert shared.is_dir()
        assert producer_prune.has_staging_cleanup_guard(shared)
        producer_prune.release_staging_cleanup_guard(shared)

    # Guard-creation failure (ENOSPC) refuses BEFORE launching native work.
    compose_called: list[bool] = []
    monkeypatch.setattr(local_install_source, "compose", lambda *_a, **_kw: compose_called.append(True))
    monkeypatch.setattr(
        producer_prune,
        "acquire_staging_cleanup_guard",
        lambda p: (_ for _ in ()).throw(producer.LocalPromotionError(f"ENOSPC creating {p}")),
    )
    with pytest.raises(producer.LocalPromotionError, match="ENOSPC"):
        producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv", force=True)
    assert compose_called == []


def test_prune_local_skips_sibling_cleanup_while_in_progress_marker_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev1 = base_tests._make_repo(tmp_path)
    base_tests._install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"
    producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")

    recovery_stage = output.parent / f".{output.name}.staging-abcdef012345"
    recovery_stage.mkdir()
    (output / producer_fs.IN_PROGRESS_MARKER_NAME).write_text('{"nonce":"mid-mirror"}\n', encoding="utf-8")

    pruned = producer.prune_local(output, retain_retired_seconds=0.0)
    assert pruned["pruned_staging"] == []
    assert recovery_stage.is_dir()
