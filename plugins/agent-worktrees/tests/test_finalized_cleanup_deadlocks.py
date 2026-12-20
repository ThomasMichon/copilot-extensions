"""Regression tests for Class A, Class B, and bulk-paired FINAL worktree cleanup deadlocks.

Covers:
- Class A: cleanup of already-finalized local children whose
  pre-receiving-allocation same-host parent checkout was already Git-retired,
  including former worktree roots and ``#session`` owner refs.
- Class B: joint paired cleanup of finalized pairs whose harness checkout was
  already Git-retired before ``.paired-cleanup.json`` receipts existed, while
  preserving refusal for raw ``rmtree`` / unmerged / live / held / open-follow-up
  cases.
- Bulk paired cleanup omission & scan perf: finalized ``dispatch_attempt`` pairs
  included in ``--clean --paired`` and unfinalized / already-retired pairs
  fast-skipped before lock/git overhead.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any, Callable, cast

import pytest
import yaml
import test_creation_tail_repair as fixture_source

from agent_worktrees import cleanup_gc_cli, cleanup_reap, config as cfg, execution_spaces, finalize_lock
from agent_worktrees import git_ops, launch_seed_state, paired_cleanup, paired_cleanup_bulk
from agent_worktrees import permissions, procs, psmux_observation, sessions, tracking
from pr_test_helpers import _git
from test_local_worktree_authority import local_worktree  # noqa: F401

_creation_anchor_seed = fixture_source._creation_anchor_seed
_native_list_mux_sessions = sessions._list_mux_sessions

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
def existing_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _creation_anchor_seed: Path,
) -> SimpleNamespace:
    build = cast(Callable[..., SimpleNamespace], fixture_source._creation_fixture)
    fixture = build(tmp_path, monkeypatch, anchor_seed=_creation_anchor_seed)
    for anchor in fixture.anchors.values():
        exclude = anchor / ".git" / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as stream:
            stream.write("\n.github/copilot/settings.local.json\n")
    launch_seed_state.take(fixture.record.yaml_path, seed_id=fixture.seed.seed_id)
    monkeypatch.setattr(sessions, "verify_worktree_active", lambda record, **kw: sessions.LiveVerdict())
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda records: sessions.SessionContext())
    monkeypatch.setattr(procs, "processes_with_cwd_under", lambda *args, **kwargs: [])
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda path: None)
    return fixture


def _make_finalized_pair(fixture: SimpleNamespace) -> tuple[tracking.WorktreeRecord, tracking.WorktreeRecord]:
    from agent_worktrees import context_cli, output

    with output.capture_json_output() as stream:
        code = context_cli.cmd_knowledge_dispatch([
            "repair-pair", "--worktree-id", fixture.record.worktree_id, "--json",
            "--apply", "--creation-nonce", fixture.record.creation_nonce,
        ])
    assert code == 0, stream.getvalue()
    parent = tracking.load_record(fixture.record.yaml_path)
    child = tracking.find_paired_record(parent)
    assert child is not None
    (Path(parent.worktree_path) / ".github" / "copilot" / "settings.local.json").unlink()
    for anchor in fixture.anchors.values():
        git_ops.git("fetch", "origin", "main", cwd=anchor)
    child_head = git_ops.git("rev-parse", "HEAD", cwd=child.worktree_path).stdout.strip()
    child.status = "finalized"
    child.completed_at = "2026-11-10T10:00:00"
    child.finalized_checkout = {"branch": child.branch, "head": child_head}
    tracking.save_record(child)
    assert parent.pair_ref is not None
    tracking.settle_resource_claim(parent, parent.pair_ref)
    tracking.release_resource_claim(parent, parent.pair_ref)
    parent = tracking.load_record(parent.yaml_path)
    parent_head = git_ops.git("rev-parse", "HEAD", cwd=parent.worktree_path).stdout.strip()
    parent.status = "finalized"
    parent.completed_at = "2026-11-10T10:05:00"
    parent.finalized_checkout = {"branch": parent.branch, "head": parent_head}
    tracking.save_record(parent)
    return tracking.load_record(parent.yaml_path), tracking.load_record(child.yaml_path)


def _git_retire_checkout(anchor: Path, checkout_path: str, branch: str) -> None:
    git_ops.git("worktree", "remove", "--force", checkout_path, cwd=anchor)
    git_ops.git("branch", "-D", branch, cwd=anchor)


def _joint_cli(
    parent: tracking.WorktreeRecord, capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any]]:
    from agent_worktrees import output

    parser = argparse.ArgumentParser()
    cleanup_gc_cli.add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["cleanup", "--worktree-id", parent.worktree_id, "--paired", "--json"])
    with output.capture_json_output() as stream:
        code = cleanup_gc_cli._cleanup_one(args)
    capsys.readouterr()
    return code, json.loads(stream.getvalue())


@pytest.fixture
def class_a_fixture(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    """Finalized local legacy child whose same-host parent was Git-retired."""
    fixture: SimpleNamespace = request.getfixturevalue("local_worktree")
    fixture.data["status"] = "finalized"
    fixture.data["completed_at"] = "2026-11-10T10:00:00"
    fixture.data["resources"] = []
    fixture.data["owner_ref"] = "old-host/example/retired-parent"
    fixture.ledger.write_text(yaml.safe_dump(fixture.data), encoding="utf-8")

    # Create a real Git worktree for the parent and retire it properly via Git.
    parent_checkout = fixture.checkout.parent / "retired-parent"
    parent_branch = "worktree/retired-parent"
    _git("worktree", "add", "-b", parent_branch, str(parent_checkout), cwd=fixture.anchor)
    _git_retire_checkout(fixture.anchor, str(parent_checkout), parent_branch)

    fixture.parent_path = fixture.ledger.parent / "retired-parent.yaml"
    fixture.parent_data = {
        **fixture.data,
        "worktree_id": "retired-parent",
        "status": "finalized",
        "completed_at": "2026-11-10T10:05:00",
        "reaped_at": "2026-11-16T13:19:52",
        "owner_ref": None,
        "branch": parent_branch,
        "worktree_path": str(parent_checkout),
        "resources": [{
            "kind": "worktree",
            "ref": f"old-host/example/{fixture.checkout.name}",
            "state": "released",
            "created_at": "2026-11-06T12:00:00",
        }],
    }
    fixture.parent_path.write_text(yaml.safe_dump(fixture.parent_data), encoding="utf-8")
    fixture.config = fixture.load()
    monkeypatch.setattr(sessions, "verify_worktree_active", lambda record, **kw: sessions.LiveVerdict())
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda records: sessions.SessionContext())
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda path: None)
    return fixture


# ---------------------------------------------------------------------------
# Class A: finalized local child with retired same-host parent
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("parent_status", ["active", "complete", "finalized", "archived"])
@pytest.mark.parametrize("with_session", [False, True])
def test_cleanup_removes_finalized_child_with_retired_parent(
    class_a_fixture: SimpleNamespace, parent_status: str, with_session: bool,
) -> None:
    if with_session:
        class_a_fixture.data["owner_ref"] = "old-host/example/retired-parent#00000000-0000-4000-8000-000000000042"
        class_a_fixture.ledger.write_text(yaml.safe_dump(class_a_fixture.data), encoding="utf-8")
    class_a_fixture.parent_data["status"] = parent_status
    class_a_fixture.parent_path.write_text(yaml.safe_dump(class_a_fixture.parent_data), encoding="utf-8")

    # Non-cleanup mutation MUST still refuse (no weakening of ordinary / finalize gates).
    loaded = tracking.load_record(class_a_fixture.ledger)
    with pytest.raises(execution_spaces.ExecutionSpaceError, match="original receiving allocation"):
        execution_spaces.require_record_mutation(loaded, class_a_fixture.config)

    # Cleanup revalidation & reap succeeds cleanly.
    res = cleanup_gc_cli._revalidate_cleanup_safety(
        class_a_fixture.checkout.name,
        repo=class_a_fixture.config.default_repo,
        tracking_path=class_a_fixture.ledger.parent,
        reap=lambda rec, info: cleanup_reap._reap_locked(
            rec, info, class_a_fixture.config.default_repo, class_a_fixture.ledger.parent,
        ),
    )
    assert res.cleanable and res.failures == 0, (res.reason, res.warnings)
    assert not class_a_fixture.checkout.exists()
    retired = tracking.load_record(class_a_fixture.ledger)
    assert retired.status == "archived" and retired.reaped_at


def test_cleanup_removes_finalized_child_under_former_worktree_root(
    class_a_fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    future_root = class_a_fixture.anchor.parent / "future-worktree-root"
    future_root.mkdir()
    relocated = replace(
        class_a_fixture.config,
        repos={"example": replace(class_a_fixture.config.default_repo, worktree_root=str(future_root))},
    )
    monkeypatch.setattr(cfg, "load_project_config", lambda *a, **kw: relocated)

    res = cleanup_gc_cli._revalidate_cleanup_safety(
        class_a_fixture.checkout.name,
        repo=relocated.default_repo,
        tracking_path=class_a_fixture.ledger.parent,
        reap=lambda rec, info: cleanup_reap._reap_locked(
            rec, info, relocated.default_repo, class_a_fixture.ledger.parent,
        ),
    )
    assert res.cleanable and res.failures == 0, (res.reason, res.warnings)
    assert not class_a_fixture.checkout.exists()


@pytest.mark.parametrize("fault", [
    "parent-finalizing",
    "parent-dehydrated",
    "parent-rmtree-still-registered",
    "parent-held-claim",
    "parent-missing-claim",
    "parent-duplicate-claim",
    "parent-handoff-bundle",
    "child-not-finalized",
])
def test_cleanup_refuses_finalized_child_when_retired_parent_unproven(
    class_a_fixture: SimpleNamespace, fault: str,
) -> None:
    parent = class_a_fixture.parent_data
    if fault == "parent-finalizing":
        parent["status"] = "finalizing"
    elif fault == "parent-dehydrated":
        catalog = Path(parent["worktree_path"]).parent / ".dehydrated" / f"{parent['worktree_id']}.json"
        catalog.parent.mkdir(parents=True, exist_ok=True)
        catalog.write_text('{"stage": "dehydrated"}\n', encoding="utf-8")
    elif fault == "parent-rmtree-still-registered":
        _git("worktree", "add", "-b", parent["branch"], parent["worktree_path"], cwd=class_a_fixture.anchor)
        shutil.rmtree(parent["worktree_path"])
    elif fault == "parent-held-claim":
        parent["resources"][0]["state"] = "active"
    elif fault == "parent-missing-claim":
        parent["resources"] = []
    elif fault == "parent-duplicate-claim":
        parent["resources"].append(dict(parent["resources"][0]))
    elif fault == "parent-handoff-bundle":
        parent["resources"][0]["handoff_bundle"] = "bundle-1"
    elif fault == "child-not-finalized":
        class_a_fixture.data["status"] = "active"
        class_a_fixture.ledger.write_text(yaml.safe_dump(class_a_fixture.data), encoding="utf-8")

    class_a_fixture.parent_path.write_text(yaml.safe_dump(parent), encoding="utf-8")

    res = cleanup_gc_cli._revalidate_cleanup_safety(
        class_a_fixture.checkout.name,
        repo=class_a_fixture.config.default_repo,
        tracking_path=class_a_fixture.ledger.parent,
    )
    assert not res.cleanable
    assert "original receiving allocation" in res.reason
    assert "Next step:" in res.reason
    assert class_a_fixture.checkout.exists()


# ---------------------------------------------------------------------------
# Class B: pre-joint-cleanup finalized pairs whose harness was Git-retired
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("parent_reaped", [True, False])
def test_paired_cleanup_removes_orphaned_finalized_companion_after_harness_git_retired(
    existing_pair: SimpleNamespace, capsys: pytest.CaptureFixture[str], parent_reaped: bool,
) -> None:
    parent, child = _make_finalized_pair(existing_pair)
    _git_retire_checkout(existing_pair.anchors["harness"], parent.worktree_path, parent.branch)
    if parent_reaped:
        parent = tracking.load_record(parent.yaml_path)
        parent.reaped_at = "2026-11-16T13:19:52"
        tracking.save_record(parent)

    assert not Path(parent.worktree_path).exists()
    assert Path(child.worktree_path).is_dir()
    assert not paired_cleanup.journal_path(parent).exists()

    code, report = _joint_cli(parent, capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    assert not Path(child.worktree_path).exists()
    assert not git_ops.local_branch_exists(child.branch, cwd=existing_pair.anchors["knowledge"])
    receipt = json.loads(paired_cleanup.journal_path(parent).read_text(encoding="utf-8"))
    assert receipt["phase"] == "completed"
    for member in (parent, child):
        retained = tracking.load_record(member.yaml_path)
        assert retained.status == "finalized" and retained.reaped_at

    # Second run is an idempotent already_retired no-op.
    code2, report2 = _joint_cli(parent, capsys)
    assert code2 == 0 and report2["already_retired"] and not report2["removed"], json.dumps(report2)


def test_paired_cleanup_removes_orphaned_companion_when_harness_left_merged_branch(
    existing_pair: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    """Git-removed finalized harness whose local branch remains at its merged finalized head cleans up cleanly."""
    parent, child = _make_finalized_pair(existing_pair)
    # Remove the harness worktree via Git (unregistered) but leave its merged local branch behind.
    git_ops.git("worktree", "remove", "--force", parent.worktree_path, cwd=existing_pair.anchors["harness"])
    assert not Path(parent.worktree_path).exists()
    assert git_ops.local_branch_exists(parent.branch, cwd=existing_pair.anchors["harness"])

    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    assert not Path(child.worktree_path).exists()
    assert not git_ops.local_branch_exists(parent.branch, cwd=existing_pair.anchors["harness"])
    assert not git_ops.local_branch_exists(child.branch, cwd=existing_pair.anchors["knowledge"])


@pytest.mark.parametrize("fault", [
    "unmerged-branch",
    "moved-after-finalize",
    "missing-configured-remote-with-other-remote",
    "same-named-merged-tag-collision",
])
def test_paired_cleanup_refuses_orphaned_companion_when_harness_leftover_branch_is_unsettled(
    existing_pair: SimpleNamespace, capsys: pytest.CaptureFixture[str], fault: str,
) -> None:
    parent, child = _make_finalized_pair(existing_pair)
    if fault in {"unmerged-branch", "missing-configured-remote-with-other-remote", "same-named-merged-tag-collision"}:
        p = Path(parent.worktree_path) / "unmerged.txt"
        p.write_text("keep\n", encoding="utf-8")
        _git("add", "unmerged.txt", cwd=Path(parent.worktree_path))
        _git("-c", "user.name=Fixture", "-c", "user.email=f@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-m", "unmerged", cwd=Path(parent.worktree_path))
        head = _git("rev-parse", "HEAD", cwd=Path(parent.worktree_path))
        loaded = tracking.load_record(parent.yaml_path)
        loaded.finalized_checkout = {"branch": loaded.branch, "head": head}
        tracking.save_record(loaded)
        git_ops.git("worktree", "remove", "--force", parent.worktree_path, cwd=existing_pair.anchors["harness"])
        if fault == "missing-configured-remote-with-other-remote":
            _git("remote", "rename", "origin", "backup", cwd=existing_pair.anchors["harness"])
        elif fault == "same-named-merged-tag-collision":
            _git("tag", parent.branch, "refs/remotes/origin/main", cwd=existing_pair.anchors["harness"])
    else:
        git_ops.git("worktree", "remove", "--force", parent.worktree_path, cwd=existing_pair.anchors["harness"])
        loaded = tracking.load_record(parent.yaml_path)
        loaded.finalized_checkout = {"branch": loaded.branch, "head": "0" * 40}
        tracking.save_record(loaded)

    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 1 and not report["removed"], json.dumps(report)
    assert "existing validated joint-cleanup receipt" in report["reason"]
    assert Path(child.worktree_path).is_dir()
    if fault in {"missing-configured-remote-with-other-remote", "same-named-merged-tag-collision"}:
        assert git_ops.local_branch_exists(parent.branch, cwd=existing_pair.anchors["harness"])


def test_unpaired_cleanup_keeps_absent_finalized_harness_when_companion_still_exists(
    existing_pair: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Absent finalized harness whose companion checkout still exists stays visible with --paired guidance."""
    parent, child = _make_finalized_pair(existing_pair)
    git_ops.git("worktree", "remove", "--force", parent.worktree_path, cwd=existing_pair.anchors["harness"])

    harness_tdir = parent.yaml_path.parent
    harness_cfg = existing_pair.configs["harness"]
    monkeypatch.setattr(cfg, "load_config", lambda *a, **kw: harness_cfg)
    monkeypatch.setattr(cfg, "tracking_dir", lambda project=None: harness_tdir)
    monkeypatch.setattr(cfg, "active_project", lambda: harness_cfg.repo_name)

    parser = argparse.ArgumentParser()
    cleanup_gc_cli.add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["cleanup"])
    rc = cleanup_gc_cli.cmd_cleanup(args)
    out = capsys.readouterr()
    combined = out.out + out.err

    assert rc == 0, combined
    assert parent.worktree_id in combined
    assert f"--project {parent.repo} cleanup --worktree-id {parent.worktree_id} --paired" in combined
    assert Path(child.worktree_path).is_dir()


def test_unpaired_cleanup_preserves_unfinished_receipt_pair_when_both_checkouts_absent(
    existing_pair: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """An interrupted joint cleanup (unfinished .paired-cleanup.json) stays visible even when both dirs are gone."""
    parent, child = _make_finalized_pair(existing_pair)
    git_ops.git("worktree", "remove", "--force", parent.worktree_path, cwd=existing_pair.anchors["harness"])
    git_ops.git("worktree", "remove", "--force", child.worktree_path, cwd=existing_pair.anchors["knowledge"])
    paired_cleanup.journal_path(parent).write_text('{"version": 2}\n', encoding="utf-8")

    harness_tdir = parent.yaml_path.parent
    harness_cfg = existing_pair.configs["harness"]
    monkeypatch.setattr(cfg, "load_config", lambda *a, **kw: harness_cfg)
    monkeypatch.setattr(cfg, "tracking_dir", lambda project=None: harness_tdir)
    monkeypatch.setattr(cfg, "active_project", lambda: harness_cfg.repo_name)

    parser = argparse.ArgumentParser()
    cleanup_gc_cli.add_parsers(parser.add_subparsers(dest="command"))
    rc = cleanup_gc_cli.cmd_cleanup(parser.parse_args(["cleanup"]))
    out = capsys.readouterr()
    combined = out.out + out.err

    assert rc == 0, combined
    assert parent.worktree_id in combined
    assert f"--project {parent.repo} cleanup --worktree-id {parent.worktree_id} --paired" in combined


def test_unpaired_cleanup_skips_absent_paired_tombstones_and_routes_extant_pairs_to_paired(
    existing_pair: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Unpaired cleanup --clean omits absent finalized paired tombstones and skips extant pairs with --paired guidance."""
    parent, child = _make_finalized_pair(existing_pair)
    knowledge_tdir = child.yaml_path.parent
    knowledge_cfg = existing_pair.configs["knowledge"]

    # Add absent finalized paired tombstones that should not be printed as (gone) or revalidated.
    for idx in range(5):
        wid = f"gone-pair-{idx}-k"
        tomb = tracking.WorktreeRecord(
            worktree_id=wid,
            branch=f"worktree/{wid}",
            worktree_path=str(existing_pair.roots["knowledge"] / wid),
            repo=child.repo,
            machine=child.machine,
            platform=child.platform,
            started_at="2026-10-01T10:00:00",
            last_resumed_at="2026-10-01T10:00:00",
            resume_count=0,
            title=None,
            status="finalized",
            completed_at="2026-10-01T11:00:00",
            reaped_at="2026-10-02T11:00:00",
            pair_id=f"pair-gone-{idx}",
            pair_role="knowledge",
            pair_kind="worktree",
            pair_ref=f"{child.execution_machine}/{parent.repo}/gone-pair-{idx}",
        )
        tracking.save_record(tomb, knowledge_tdir / f"{wid}.yaml")

    # Add one ordinary unpaired finalized worktree in the same knowledge repo so --clean has real work.
    unpaired_id = "plain-final-1234"
    unpaired_path = existing_pair.roots["knowledge"] / unpaired_id
    unpaired_branch = f"worktree/{unpaired_id}"
    _git("worktree", "add", "-b", unpaired_branch, str(unpaired_path), cwd=existing_pair.anchors["knowledge"])
    unpaired_head = _git("rev-parse", "HEAD", cwd=unpaired_path)
    unpaired_rec = tracking.WorktreeRecord(
        worktree_id=unpaired_id,
        branch=unpaired_branch,
        worktree_path=str(unpaired_path),
        repo=child.repo,
        machine=child.machine,
        platform=child.platform,
        started_at="2026-11-10T10:00:00",
        last_resumed_at="2026-11-10T10:00:00",
        resume_count=0,
        title=None,
        status="finalized",
        completed_at="2026-11-10T11:00:00",
        finalized_checkout={"branch": unpaired_branch, "head": unpaired_head},
    )
    tracking.save_record(unpaired_rec, knowledge_tdir / f"{unpaired_id}.yaml")

    monkeypatch.setattr(cfg, "load_config", lambda *a, **kw: knowledge_cfg)
    monkeypatch.setattr(cfg, "tracking_dir", lambda project=None: knowledge_tdir)
    monkeypatch.setattr(cfg, "active_project", lambda: knowledge_cfg.repo_name)

    parser = argparse.ArgumentParser()
    cleanup_gc_cli.add_parsers(parser.add_subparsers(dest="command"))
    args = parser.parse_args(["cleanup", "--clean"])
    rc = cleanup_gc_cli.cmd_cleanup(args)
    out = capsys.readouterr()
    combined = out.out + out.err

    assert rc == 0, combined
    assert "(gone)" not in combined
    assert "gone-pair-0-k" not in combined
    assert child.worktree_id in combined
    assert f"--project {parent.repo} cleanup --worktree-id {parent.worktree_id} --paired" in combined
    assert "Cleaned 1 session(s)." in combined
    assert "warning(s)" not in combined
    assert not unpaired_path.exists()
    assert Path(child.worktree_path).is_dir()


def test_paired_cleanup_removes_pre_nonce_orphaned_finalized_companion_after_harness_git_retired(
    existing_pair: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    """Historical pre-nonce finalized pairs whose harness was Git-retired mint nonces and clean up cleanly."""
    parent, child = _make_finalized_pair(existing_pair)
    _git_retire_checkout(existing_pair.anchors["harness"], parent.worktree_path, parent.branch)
    for member in (parent, child):
        doc = yaml.safe_load(member.yaml_path.read_text(encoding="utf-8"))
        doc.pop("creation_nonce", None)
        doc.pop("receiving_allocation", None)
        member.yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    assert not Path(child.worktree_path).exists()
    assert not git_ops.local_branch_exists(child.branch, cwd=existing_pair.anchors["knowledge"])
    for member in (parent, child):
        retained = tracking.load_record(member.yaml_path)
        assert retained.creation_nonce
        assert retained.status == "finalized" and retained.reaped_at


def test_paired_harness_with_orphaned_external_owner_repairs_then_cleans_up_jointly(
    existing_pair: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Paired harness with permanently gone external owner_ref gives actionable guidance, repairs via doctor, then cleans up."""
    from agent_worktrees import orphaned_owner_repair, output, session_liveness

    parent, child = _make_finalized_pair(existing_pair)
    doc = yaml.safe_load(parent.yaml_path.read_text(encoding="utf-8"))
    doc["owner_ref"] = f"{parent.execution_machine}/{parent.repo}/gone-creator-9999#00000000-0000-4000-8000-000000000077"
    doc.pop("receiving_allocation", None)
    parent.yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    # Guidance should point to doctor --repair-orphaned-owner, not loop back to --paired.
    loaded_parent = tracking.load_record(parent.yaml_path)
    parent_cfg = execution_spaces.project_record_config(loaded_parent)
    with pytest.raises(execution_spaces.OwnedChildParentUnprovenError, match="--repair-orphaned-owner"):
        execution_spaces.require_record_mutation(loaded_parent, parent_cfg)

    monkeypatch.setattr(sessions, "has_mux_session", lambda *a, **k: False)
    monkeypatch.setattr(session_liveness, "session_liveness", lambda _sid: "dead")
    monkeypatch.setattr(cfg, "project_name", lambda: parent.repo)
    monkeypatch.setattr(cfg, "tracking_dir", lambda project=None: parent.yaml_path.parent)
    args = argparse.Namespace(repair_orphaned_owner=parent.worktree_id, fix=True, json=True)
    with output.capture_json_output() as stream:
        rc = orphaned_owner_repair.targeted_doctor(args)
    assert rc == 0, stream.getvalue()
    rep = json.loads(stream.getvalue())
    assert rep["repaired"] and rep["error"] is None

    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    assert not Path(parent.worktree_path).exists()
    assert not Path(child.worktree_path).exists()


def test_paired_cleanup_handles_combined_class_a_and_b_retired_grandparent(
    existing_pair: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _make_finalized_pair(existing_pair)
    # Create a Git-retired grandparent harness record that owns `parent`.
    gp_id = "host-win-20261010-090000-gp01"
    gp_path = existing_pair.roots["harness"] / gp_id
    gp_branch = f"worktree/{gp_id}"
    _git("worktree", "add", "-b", gp_branch, str(gp_path), cwd=existing_pair.anchors["harness"])
    _git_retire_checkout(existing_pair.anchors["harness"], str(gp_path), gp_branch)

    gp_yaml = parent.yaml_path.parent / f"{gp_id}.yaml"
    gp_rec = tracking.WorktreeRecord(
        worktree_id=gp_id,
        branch=gp_branch,
        worktree_path=str(gp_path),
        repo=parent.repo,
        machine=parent.machine,
        platform=parent.platform,
        started_at="2026-10-10T09:00:00",
        last_resumed_at="2026-10-10T09:00:00",
        resume_count=0,
        title="Grandparent",
        status="finalized",
        completed_at="2026-10-10T10:00:00",
        reaped_at="2026-10-11T10:00:00",
        creation_nonce="gp-nonce-1234",
        resources=[tracking.ResourceClaim(
            kind="worktree",
            ref=f"{parent.execution_machine}/{parent.repo}/{parent.worktree_id}",
            state="released",
            created_at="2026-10-13T10:00:00",
        )],
    )
    tracking.save_record(gp_rec, gp_yaml)

    # Point `parent` at grandparent (with #session suffix) and Git-retire `parent`.
    doc = yaml.safe_load(parent.yaml_path.read_text(encoding="utf-8"))
    doc["owner_ref"] = f"{parent.execution_machine}/{parent.repo}/{gp_id}#00000000-0000-4000-8000-000000000099"
    doc.pop("receiving_allocation", None)
    doc["reaped_at"] = "2026-11-16T13:19:52"
    parent.yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _git_retire_checkout(existing_pair.anchors["harness"], parent.worktree_path, parent.branch)

    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    assert not Path(child.worktree_path).exists()


@pytest.mark.parametrize("fault", [
    "primary-rmtree-only",
    "primary-open-follow-up",
    "primary-held-pair-claim",
    "primary-missing-pair-claim",
    "primary-live-session",
    "companion-unmerged",
    "companion-dirty",
    "companion-effort-agenda",
    "companion-absent-harness-present",
])
def test_paired_cleanup_refuses_legacy_retired_primary_on_safety_violations(
    existing_pair: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], fault: str,
) -> None:
    parent, child = _make_finalized_pair(existing_pair)
    if fault == "primary-rmtree-only":
        shutil.rmtree(parent.worktree_path)
    elif fault == "companion-absent-harness-present":
        _git_retire_checkout(existing_pair.anchors["knowledge"], child.worktree_path, child.branch)
    else:
        _git_retire_checkout(existing_pair.anchors["harness"], parent.worktree_path, parent.branch)

    if fault == "primary-open-follow-up":
        loaded = tracking.load_record(parent.yaml_path)
        loaded.follow_up = True
        tracking.save_record(loaded)
    elif fault == "primary-held-pair-claim":
        doc = yaml.safe_load(parent.yaml_path.read_text(encoding="utf-8"))
        for c in doc.get("resources") or []:
            if c.get("ref") == parent.pair_ref:
                c["state"] = "active"
        parent.yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    elif fault == "primary-missing-pair-claim":
        doc = yaml.safe_load(parent.yaml_path.read_text(encoding="utf-8"))
        doc["resources"] = []
        parent.yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    elif fault == "primary-live-session":
        monkeypatch.setattr(
            sessions, "verify_worktree_active",
            lambda rec, **kw: sessions.LiveVerdict(active=rec.worktree_id == parent.worktree_id),
        )
    elif fault == "companion-unmerged":
        p = Path(child.worktree_path) / "unmerged.txt"
        p.write_text("keep\n", encoding="utf-8")
        _git("add", "unmerged.txt", cwd=Path(child.worktree_path))
        _git("-c", "user.name=Fixture", "-c", "user.email=f@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-m", "unmerged", cwd=Path(child.worktree_path))
    elif fault == "companion-dirty":
        (Path(child.worktree_path) / "dirty.txt").write_text("keep\n", encoding="utf-8")
    elif fault == "companion-effort-agenda":
        with (existing_pair.anchors["knowledge"] / ".git" / "info" / "exclude").open("a") as stream:
            stream.write("\n.effort-agenda/\n")
        retained = Path(child.worktree_path) / ".effort-agenda" / "lane" / "keep.bin"
        retained.parent.mkdir(parents=True)
        retained.write_bytes(b"keep")

    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 1 and not report["removed"], json.dumps(report)
    if fault != "companion-absent-harness-present":
        assert Path(child.worktree_path).is_dir()
    if fault in {"primary-rmtree-only", "companion-absent-harness-present"}:
        assert "existing validated joint-cleanup receipt" in report["reason"]


# ---------------------------------------------------------------------------
# Bulk paired cleanup omission & fast-skip perf
# ---------------------------------------------------------------------------

def test_bulk_paired_cleanup_includes_finalized_dispatch_attempt_and_skips_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tdir = tmp_path / "worktrees"
    tdir.mkdir()
    for wid, status, dispatch in [
        ("wt-dispatched-final", "finalized", tracking.DispatchAttempt(
            task_id="task-1", reservation_key="res-1", attempt=1,
            driver="bridge", supervisor="local", creator_machine="test-host",
        )),
        ("wt-dispatched-active", "active", tracking.DispatchAttempt(
            task_id="task-2", reservation_key="res-2", attempt=1,
            driver="bridge", supervisor="local", creator_machine="test-host",
        )),
        ("wt-plain-final", "finalized", None),
    ]:
        rec = tracking.WorktreeRecord(
            worktree_id=wid,
            branch=f"worktree/{wid}",
            worktree_path=str(tdir / wid),
            repo="harness-repo",
            machine="test-host",
            platform="windows",
            started_at="2026-11-10T10:00:00",
            last_resumed_at="2026-11-10T10:00:00",
            resume_count=0,
            title=None,
            status=status,  # type: ignore[arg-type]
            completed_at="2026-11-10T11:00:00" if status == "finalized" else None,
            pair_id=f"pair-{wid}",
            pair_role="harness",
            pair_kind="worktree",
            pair_ref=f"test-host/knowledge-repo/{wid}-k",
            dispatch_attempt=dispatch,
        )
        tracking.save_record(rec, tdir / f"{wid}.yaml")

    monkeypatch.setattr("agent_worktrees.config.tracking_dir", lambda: tdir)
    ids = paired_cleanup_bulk._candidate_pair_ids()
    assert "wt-dispatched-final" in ids
    assert "wt-plain-final" in ids
    assert "wt-dispatched-active" not in ids


def test_reap_pair_fast_skips_unfinalized_and_already_retired_without_locks(
    existing_pair: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _make_finalized_pair(existing_pair)
    # Mark parent active (unfinalized) and verify FinalizeLock is never touched.
    active_parent = tracking.load_record(parent.yaml_path)
    active_parent.status = "active"
    tracking.save_record(active_parent)

    def forbid_lock(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("FinalizeLock should not be acquired for fast-skipped pair")

    with monkeypatch.context() as mp:
        mp.setattr(finalize_lock, "FinalizeLock", forbid_lock)
        report = paired_cleanup.reap_pair(parent.worktree_id)
    assert not report["ok"] and not report["removed"]
    assert "harness member not finalized" in report["reason"]

    # Now finalize & complete joint cleanup, then verify already_retired fast-skips locks too.
    active_parent.status = "finalized"
    tracking.save_record(active_parent)
    code, done = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 0 and done["removed"], json.dumps(done)

    with monkeypatch.context() as mp:
        mp.setattr(finalize_lock, "FinalizeLock", forbid_lock)
        report2 = paired_cleanup.reap_pair(parent.worktree_id)
    assert report2["ok"] and report2["already_retired"] and not report2["removed"]


def test_bulk_candidate_pair_ids_skips_historically_absent_pairs_but_keeps_extant_and_orphaned_companions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bulk --clean --paired skips pre-receipt finalized pairs absent on both sides without skipping orphaned -k siblings."""
    from agent_worktrees import paired_cleanup_bulk, paired_cleanup_state

    harness_tdir = tmp_path / "repos" / "harness-repo" / "worktrees"
    knowledge_tdir = tmp_path / "repos" / "knowledge-repo" / "worktrees"
    harness_tdir.mkdir(parents=True)
    knowledge_tdir.mkdir(parents=True)

    def _write_pair(
        wid: str,
        *,
        primary_exists: bool,
        sibling_exists: bool,
        primary_status: str = "finalized",
        sibling_status: str = "finalized",
        with_receipt: bool = False,
        with_sibling_yaml: bool = True,
    ) -> None:
        p_path = tmp_path / "checkouts" / "harness" / wid
        s_path = tmp_path / "checkouts" / "knowledge" / f"{wid}-k"
        if primary_exists:
            p_path.mkdir(parents=True, exist_ok=True)
        if sibling_exists:
            s_path.mkdir(parents=True, exist_ok=True)
        p_rec = tracking.WorktreeRecord(
            worktree_id=wid,
            branch=f"worktree/{wid}",
            worktree_path=str(p_path),
            repo="harness-repo",
            machine="test-host",
            platform="windows",
            started_at="2026-11-01T10:00:00",
            last_resumed_at="2026-11-01T10:00:00",
            resume_count=0,
            title=None,
            status=primary_status,  # type: ignore[arg-type]
            completed_at="2026-11-01T11:00:00" if primary_status == "finalized" else None,
            pair_id=f"pair-{wid}",
            pair_role="harness",
            pair_kind="worktree",
            pair_ref=f"test-host/knowledge-repo/{wid}-k",
        )
        tracking.save_record(p_rec, harness_tdir / f"{wid}.yaml")
        if with_receipt:
            (harness_tdir / f"{wid}.paired-cleanup.json").write_text('{"version": 2}\n', encoding="utf-8")
        if with_sibling_yaml:
            s_rec = tracking.WorktreeRecord(
                worktree_id=f"{wid}-k",
                branch=f"worktree/{wid}-k",
                worktree_path=str(s_path),
                repo="knowledge-repo",
                machine="test-host",
                platform="windows",
                started_at="2026-11-01T10:00:00",
                last_resumed_at="2026-11-01T10:00:00",
                resume_count=0,
                title=None,
                status=sibling_status,  # type: ignore[arg-type]
                completed_at="2026-11-01T11:00:00" if sibling_status == "finalized" else None,
                pair_id=f"pair-{wid}",
                pair_role="knowledge",
                pair_kind="worktree",
                pair_ref=f"test-host/harness-repo/{wid}",
            )
            tracking.save_record(s_rec, knowledge_tdir / f"{wid}-k.yaml")

    _write_pair("wt-historical-gone", primary_exists=False, sibling_exists=False)
    _write_pair("wt-historical-no-sib", primary_exists=False, sibling_exists=False, with_sibling_yaml=False)
    _write_pair("wt-orphaned-k", primary_exists=False, sibling_exists=True)
    _write_pair("wt-extant-both", primary_exists=True, sibling_exists=True)
    _write_pair("wt-with-receipt", primary_exists=False, sibling_exists=False, with_receipt=True)
    _write_pair("wt-active-sib", primary_exists=False, sibling_exists=False, sibling_status="active")
    # Unreadable primary path (e.g. parent replaced by file -> NotADirectoryError) and malformed companion YAML
    # must NOT abort discovery; both stay in scope for normal per-pair refusal while healthy pairs still run.
    _write_pair("wt-unreadable-path", primary_exists=False, sibling_exists=False)
    _write_pair("wt-bad-sib-yaml", primary_exists=False, sibling_exists=False)
    (knowledge_tdir / "wt-bad-sib-yaml-k.yaml").write_text("worktree_id: [unclosed\n", encoding="utf-8")

    real_absent = paired_cleanup_state.absent

    def _flaky_absent(path: str) -> bool:
        if "wt-unreadable-path" in path:
            raise PermissionError("access denied probing historical checkout")
        return bool(real_absent(path))

    monkeypatch.setattr(paired_cleanup_state, "absent", _flaky_absent)
    monkeypatch.setattr("agent_worktrees.config.tracking_dir", lambda: harness_tdir)
    monkeypatch.setattr(
        "agent_worktrees.config.project_dir",
        lambda name: tmp_path / "repos" / name,
    )

    ids = paired_cleanup_bulk._candidate_pair_ids()
    assert "wt-historical-gone" not in ids
    assert "wt-historical-no-sib" not in ids
    assert "wt-orphaned-k" in ids
    assert "wt-extant-both" in ids
    assert "wt-with-receipt" in ids
    assert "wt-active-sib" in ids
    assert "wt-unreadable-path" in ids
    assert "wt-bad-sib-yaml" in ids


def test_reap_pair_fast_fails_without_locks_when_companion_absent_and_no_receipt(
    existing_pair: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit reap_pair refuses absent-companion pairs without acquiring FinalizeLock when no receipt exists."""
    parent, child = _make_finalized_pair(existing_pair)
    shutil.rmtree(Path(parent.worktree_path))
    shutil.rmtree(Path(child.worktree_path))

    def forbid_lock(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("FinalizeLock must not be acquired for absent-companion pair without receipt")

    with monkeypatch.context() as mp:
        mp.setattr(finalize_lock, "FinalizeLock", forbid_lock)
        report = paired_cleanup.reap_pair(parent.worktree_id)
    assert not report["ok"] and not report["removed"]
    assert "missing pair checkout requires an existing validated joint-cleanup receipt" in report["reason"]
    assert "Next step:" in report["reason"]


# ---------------------------------------------------------------------------
# Windows mux retry/timeout, WinError 5 retry, and Next-step guidance
# ---------------------------------------------------------------------------

def test_list_mux_sessions_retries_once_on_transient_windows_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import platform
    from agent_remote_driver import mux_inventory, mux_observation

    calls: list[float] = []

    def observe(*, timeout: float, data_dir: Path | None = None) -> dict[str, tuple[str, int, str]]:
        calls.append(timeout)
        return {"sess-a": ("sess-a", 1, "$1:100")}

    monkeypatch.setattr(mux_observation, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(mux_observation, "_namespace", lambda value=None: "")
    monkeypatch.setattr(mux_inventory, "observe_memberships", observe)

    counts = psmux_observation.list_session_counts(timeout=5.0)
    assert counts == {"sess-a": 1}
    assert len(calls) == 1 and calls[0] > 1.5

    # First-failure / second-success and persistent-failure in sessions._list_mux_sessions
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    outcomes: list[dict[str, int] | None] = [None, {"sess-b": 0}]
    seen_timeouts: list[float] = []

    def flaky_counts(*, timeout: float = 5.0) -> dict[str, int] | None:
        seen_timeouts.append(timeout)
        return outcomes.pop(0) if outcomes else None

    monkeypatch.setattr(psmux_observation, "list_session_counts", flaky_counts)
    assert _native_list_mux_sessions(timeout=5.0) == {"sess-b": 0}
    assert len(seen_timeouts) == 2 and seen_timeouts[0] == 5.0

    # Persistent failure returns None after bounded retry.
    seen_timeouts.clear()
    assert _native_list_mux_sessions(timeout=5.0) is None
    assert len(seen_timeouts) == 2


def test_session_qualified_owner_ref_guidance_omits_unsupported_recovery_commands(
    class_a_fixture: SimpleNamespace,
) -> None:
    class_a_fixture.data["owner_ref"] = "old-host/example/retired-parent#00000000-0000-4000-8000-000000000042"
    class_a_fixture.ledger.write_text(yaml.safe_dump(class_a_fixture.data), encoding="utf-8")
    loaded = tracking.load_record(class_a_fixture.ledger)
    with pytest.raises(execution_spaces.ExecutionSpaceError) as exc_info:
        execution_spaces.require_record_mutation(loaded, class_a_fixture.config)
    msg = str(exc_info.value)
    assert "Next step:" in msg
    assert "inspect parent worktree" in msg
    assert "--recover-retired-owner old-host" not in msg


def test_paired_record_owner_ref_guidance_routes_to_joint_cleanup(
    existing_pair: SimpleNamespace,
) -> None:
    parent, child = _make_finalized_pair(existing_pair)
    _git_retire_checkout(existing_pair.anchors["harness"], parent.worktree_path, parent.branch)
    loaded_child = tracking.load_record(child.yaml_path)
    with pytest.raises(execution_spaces.ExecutionSpaceError) as exc_info:
        execution_spaces.require_record_mutation(loaded_child, existing_pair.configs["knowledge"])
    msg = str(exc_info.value)
    assert "Next step:" in msg
    assert "--paired" in msg
    assert "--recover-retired-owner" not in msg


def test_legacy_retired_primary_rejects_branch_recreated_during_liveness_probe(
    existing_pair: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    parent, child = _make_finalized_pair(existing_pair)
    _git_retire_checkout(existing_pair.anchors["harness"], parent.worktree_path, parent.branch)
    recreated = {"done": False}

    def recreate_branch_on_probe(rec: tracking.WorktreeRecord, **kw: Any) -> sessions.LiveVerdict:
        if rec.worktree_id == parent.worktree_id and not recreated["done"]:
            recreated["done"] = True
            _git("branch", parent.branch, "HEAD", cwd=existing_pair.anchors["harness"])
        return sessions.LiveVerdict()

    monkeypatch.setattr(sessions, "verify_worktree_active", recreate_branch_on_probe)
    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 1 and not report["removed"], json.dumps(report)
    assert "reappeared" in report["reason"]
    assert git_ops.local_branch_exists(parent.branch, cwd=existing_pair.anchors["harness"])
    assert Path(child.worktree_path).is_dir()


def test_atomic_json_write_retries_transient_windows_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    target = tmp_path / "config.json"
    target.write_text("{}", encoding="utf-8")
    real_replace = os.replace
    attempts = {"count": 0}

    def flaky_replace(src: str | Path, dst: str | Path) -> None:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError(13, "Access is denied")
        real_replace(src, dst)

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(os, "replace", flaky_replace)
    permissions._atomic_json_write(target, {"trusted_folders": []})
    assert attempts["count"] == 3
    assert json.loads(target.read_text(encoding="utf-8")) == {"trusted_folders": []}


def test_cleanup_guard_messages_include_actionable_next_step(
    class_a_fixture: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: None)
    res = cleanup_gc_cli._revalidate_cleanup_safety(
        class_a_fixture.checkout.name,
        repo=class_a_fixture.config.default_repo,
        tracking_path=class_a_fixture.ledger.parent,
    )
    assert not res.cleanable and res.bucket == "mux-unknown"
    assert "Next step:" in res.reason and "psmux ls" in res.reason

    paired_rec = tracking.WorktreeRecord(
        worktree_id="wt-paired", branch="worktree/wt-paired", worktree_path=str(class_a_fixture.checkout),
        repo="knowledge-repo", machine="host", platform="windows",
        started_at="2026-11-10T10:00:00", last_resumed_at="2026-11-10T10:00:00", resume_count=0,
        title=None, status="finalized", completed_at="2026-11-10T11:00:00",
        pair_id="p1", pair_role="knowledge",
        pair_kind="worktree", pair_ref="host/harness-repo/wt-paired",
    )
    with pytest.raises(ValueError, match="Next step:"):
        paired_cleanup.require_joint(paired_rec)


def _write_valid_dehydration_entry(
    checkout: Path, *, worktree_id: str, repo: str, branch: str,
    anchor: Path, head: str, creation_nonce: str | None = None,
) -> Path:
    from agent_worktrees import checkout_hydration_catalog as catalog

    entry_file = catalog.entry_path(checkout.parent, worktree_id)
    catalog.write_entry(entry_file, {
        "schema": catalog.SCHEMA,
        "schema_version": catalog.SCHEMA_VERSION,
        "stage": catalog.STAGE_DEHYDRATED,
        "identity": {
            "worktree_id": worktree_id,
            "repo": repo,
            "checkout_path": str(checkout),
            "anchor": str(anchor),
            "creation_nonce": creation_nonce,
        },
        "git": {"branch": branch, "head": head},
    })
    return entry_file


def test_cleanup_admits_finalized_child_when_active_local_parent_is_dehydrated(
    class_a_fixture: SimpleNamespace,
) -> None:
    """A genuinely dehydrated active local parent proves ownership via placement_matches."""
    parent = class_a_fixture.parent_data
    parent["status"] = "active"
    parent["reaped_at"] = None
    parent["completed_at"] = None
    class_a_fixture.parent_path.write_text(yaml.safe_dump(parent), encoding="utf-8")
    class_a_fixture.data["owner_ref"] = (
        "old-host/example/retired-parent#00000000-0000-4000-8000-000000000042"
    )
    class_a_fixture.ledger.write_text(yaml.safe_dump(class_a_fixture.data), encoding="utf-8")

    head = _git("rev-parse", "HEAD", cwd=class_a_fixture.anchor)
    entry_file = _write_valid_dehydration_entry(
        Path(parent["worktree_path"]),
        worktree_id=parent["worktree_id"],
        repo=parent["repo"],
        branch=parent["branch"],
        anchor=class_a_fixture.anchor,
        head=head,
        creation_nonce=parent.get("creation_nonce"),
    )

    # Mismatched anchor in catalog must still fail closed.
    bad = json.loads(entry_file.read_text(encoding="utf-8"))
    bad["identity"]["anchor"] = str(class_a_fixture.anchor.parent / "other-anchor")
    entry_file.write_text(json.dumps(bad), encoding="utf-8")
    refused = cleanup_gc_cli._revalidate_cleanup_safety(
        class_a_fixture.checkout.name,
        repo=class_a_fixture.config.default_repo,
        tracking_path=class_a_fixture.ledger.parent,
    )
    assert not refused.cleanable

    # Valid matching catalog entry proves the dehydrated parent and unblocks cleanup.
    bad["identity"]["anchor"] = str(class_a_fixture.anchor)
    entry_file.write_text(json.dumps(bad), encoding="utf-8")
    res = cleanup_gc_cli._revalidate_cleanup_safety(
        class_a_fixture.checkout.name,
        repo=class_a_fixture.config.default_repo,
        tracking_path=class_a_fixture.ledger.parent,
        reap=lambda rec, info: cleanup_reap._reap_locked(
            rec, info, class_a_fixture.config.default_repo, class_a_fixture.ledger.parent,
        ),
    )
    assert res.cleanable and res.failures == 0, (res.reason, res.warnings)
    assert not class_a_fixture.checkout.exists()


def test_paired_cleanup_unblocks_legacy_retired_harness_under_dehydrated_active_grandparent(
    existing_pair: SimpleNamespace, capsys: pytest.CaptureFixture[str],
) -> None:
    """Finalized missing harness owned by a dehydrated active parent."""
    parent, child = _make_finalized_pair(existing_pair)
    gp_id = "host-win-20261005-190136-gpde"
    gp_path = existing_pair.roots["harness"] / gp_id
    gp_branch = f"worktree/{gp_id}"
    _git("worktree", "add", "-b", gp_branch, str(gp_path), cwd=existing_pair.anchors["harness"])
    gp_head = _git("rev-parse", "HEAD", cwd=gp_path)
    git_ops.git("worktree", "remove", "--force", str(gp_path), cwd=existing_pair.anchors["harness"])

    gp_yaml = parent.yaml_path.parent / f"{gp_id}.yaml"
    gp_rec = tracking.WorktreeRecord(
        worktree_id=gp_id,
        branch=gp_branch,
        worktree_path=str(gp_path),
        repo=parent.repo,
        machine=parent.machine,
        platform=parent.platform,
        started_at="2026-10-05T19:01:36",
        last_resumed_at="2026-10-05T19:01:36",
        resume_count=0,
        title="Dehydrated grandparent",
        status="active",
        completed_at=None,
        creation_nonce="gp-dehyd-nonce",
        resources=[tracking.ResourceClaim(
            kind="worktree",
            ref=f"{parent.execution_machine}/{parent.repo}/{parent.worktree_id}",
            state="released",
            created_at="2026-11-18T00:26:27",
        )],
    )
    tracking.save_record(gp_rec, gp_yaml)
    _write_valid_dehydration_entry(
        gp_path,
        worktree_id=gp_id,
        repo=parent.repo,
        branch=gp_branch,
        anchor=existing_pair.anchors["harness"],
        head=gp_head,
        creation_nonce="gp-dehyd-nonce",
    )

    doc = yaml.safe_load(parent.yaml_path.read_text(encoding="utf-8"))
    doc["owner_ref"] = (
        f"{parent.execution_machine}/{parent.repo}/{gp_id}"
        "#00000000-0000-4000-8000-000000000088"
    )
    doc.pop("receiving_allocation", None)
    parent.yaml_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _git_retire_checkout(existing_pair.anchors["harness"], parent.worktree_path, parent.branch)

    code, report = _joint_cli(tracking.load_record(parent.yaml_path), capsys)
    assert code == 0 and report["removed"], json.dumps(report)
    assert not Path(child.worktree_path).exists()


def test_reap_pair_reports_rehydrate_guidance_for_dehydrated_finalized_member(
    existing_pair: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dehydrated finalized pair member reports explicit rehydrate guidance without locks."""
    parent, _child = _make_finalized_pair(existing_pair)
    parent_head = _git("rev-parse", "HEAD", cwd=Path(parent.worktree_path))
    git_ops.git(
        "worktree", "remove", "--force", parent.worktree_path,
        cwd=existing_pair.anchors["harness"],
    )
    _write_valid_dehydration_entry(
        Path(parent.worktree_path),
        worktree_id=parent.worktree_id,
        repo=parent.repo,
        branch=parent.branch,
        anchor=existing_pair.anchors["harness"],
        head=parent_head,
        creation_nonce=parent.creation_nonce,
    )

    def forbid_lock(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("FinalizeLock must not be acquired for a dehydrated pair member")

    with monkeypatch.context() as mp:
        mp.setattr(finalize_lock, "FinalizeLock", forbid_lock)
        report = paired_cleanup.reap_pair(parent.worktree_id)
    assert not report["ok"] and not report["removed"]
    assert "checkout is dehydrated; rehydrate first" in report["reason"]
    assert f"agent-worktrees -p {parent.repo} rehydrate {parent.worktree_id}" in report["reason"]


def test_fast_cleanup_scan_skips_archived_and_absent_tombstones_without_yaml_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fast cleanup scan skips archived and absent paired tombstones without full YAML parsing,
    while preserving extant, dehydrated, unfinished-receipt, and non-plain YAML records."""
    from agent_worktrees import record_io

    harness_tdir = tmp_path / "repos" / "harness-repo" / "worktrees"
    knowledge_tdir = tmp_path / "repos" / "knowledge-repo" / "worktrees"
    harness_root = tmp_path / "checkouts" / "harness"
    knowledge_root = tmp_path / "checkouts" / "knowledge"
    for directory in (harness_tdir, knowledge_tdir, harness_root, knowledge_root):
        directory.mkdir(parents=True)

    def _save(tdir: Path, rec: tracking.WorktreeRecord) -> Path:
        path = tdir / f"{rec.worktree_id}.yaml"
        tracking.save_record(rec, path)
        return path

    # 1. Archived record -> fast-skipped without YAML load.
    _save(harness_tdir, tracking.WorktreeRecord(
        worktree_id="wt-archived", branch="worktree/wt-archived",
        worktree_path=str(harness_root / "wt-archived"), repo="harness-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="archived",
        completed_at="2026-10-01T11:00:00",
    ))
    # 2. Absent finalized paired tombstone -> fast-skipped without YAML load.
    _save(harness_tdir, tracking.WorktreeRecord(
        worktree_id="wt-tomb", branch="worktree/wt-tomb",
        worktree_path=str(harness_root / "wt-tomb"), repo="harness-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-tomb", pair_role="harness", pair_kind="worktree",
        pair_ref="host/knowledge-repo/wt-tomb-k",
    ))
    _save(knowledge_tdir, tracking.WorktreeRecord(
        worktree_id="wt-tomb-k", branch="worktree/wt-tomb-k",
        worktree_path=str(knowledge_root / "wt-tomb-k"), repo="knowledge-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-tomb", pair_role="knowledge", pair_kind="worktree",
        pair_ref="host/harness-repo/wt-tomb",
    ))
    # 3. Absent finalized harness with extant orphaned companion -> MUST be loaded.
    (knowledge_root / "wt-orphan-k").mkdir()
    _save(harness_tdir, tracking.WorktreeRecord(
        worktree_id="wt-orphan", branch="worktree/wt-orphan",
        worktree_path=str(harness_root / "wt-orphan"), repo="harness-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-orphan", pair_role="harness", pair_kind="worktree",
        pair_ref="host/knowledge-repo/wt-orphan-k",
    ))
    _save(knowledge_tdir, tracking.WorktreeRecord(
        worktree_id="wt-orphan-k", branch="worktree/wt-orphan-k",
        worktree_path=str(knowledge_root / "wt-orphan-k"), repo="knowledge-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-orphan", pair_role="knowledge", pair_kind="worktree",
        pair_ref="host/harness-repo/wt-orphan",
    ))
    # 4. Absent finalized pair with .dehydrated catalog marker -> MUST NOT be fast-skipped.
    dehyd_dir = harness_root / ".dehydrated"
    dehyd_dir.mkdir()
    (dehyd_dir / "wt-dehyd.json").write_text('{"stage": "dehydrated"}\n', encoding="utf-8")
    _save(harness_tdir, tracking.WorktreeRecord(
        worktree_id="wt-dehyd", branch="worktree/wt-dehyd",
        worktree_path=str(harness_root / "wt-dehyd"), repo="harness-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-dehyd", pair_role="harness", pair_kind="worktree",
        pair_ref="host/knowledge-repo/wt-dehyd-k",
    ))
    _save(knowledge_tdir, tracking.WorktreeRecord(
        worktree_id="wt-dehyd-k", branch="worktree/wt-dehyd-k",
        worktree_path=str(knowledge_root / "wt-dehyd-k"), repo="knowledge-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-dehyd", pair_role="knowledge", pair_kind="worktree",
        pair_ref="host/harness-repo/wt-dehyd",
    ))
    # 5. Flow-style YAML active record -> _fast_header returns None and falls back to full load.
    (harness_tdir / "wt-flow.yaml").write_text(
        json.dumps({
            "worktree_id": "wt-flow",
            "branch": "worktree/wt-flow",
            "worktree_path": str(harness_root / "wt-flow"),
            "repo": "harness-repo",
            "machine": "host",
            "platform": "windows",
            "started_at": "2026-10-01T10:00:00",
            "last_resumed_at": "2026-10-01T10:00:00",
            "resume_count": 0,
            "status": "active",
        }),
        encoding="utf-8",
    )

    monkeypatch.setattr("agent_worktrees.config.project_dir", lambda name: tmp_path / "repos" / name)
    parsed: list[str] = []
    real_uncached = record_io.load_record_uncached

    def spy_uncached(path: Path) -> tracking.WorktreeRecord:
        parsed.append(path.name)
        return real_uncached(path)

    monkeypatch.setattr(tracking, "_load_record_uncached", spy_uncached)

    unpaired = paired_cleanup_bulk.list_unpaired_cleanup_records(harness_tdir)
    assert [r.worktree_id for r in unpaired] == ["wt-dehyd", "wt-flow", "wt-orphan"]
    assert "wt-archived.yaml" not in parsed
    assert "wt-tomb.yaml" not in parsed
    assert "wt-tomb-k.yaml" not in parsed

    parsed.clear()
    paired = paired_cleanup_bulk.list_paired_cleanup_candidates(harness_tdir)
    assert [r.worktree_id for r in paired] == ["wt-dehyd", "wt-orphan"]
    assert "wt-archived.yaml" not in parsed
    assert "wt-tomb.yaml" not in parsed
    assert "wt-tomb-k.yaml" not in parsed


def test_fast_cleanup_scan_falls_back_on_complex_yaml_and_returns_isolated_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quoted keys, indented top-level mappings, incomplete dispatch_attempt
    mappings, and wrapped plain scalars fall back to the full YAML loader, and
    unpaired cleanup returns independent record copies (safe for PR mutation)."""
    harness_tdir = tmp_path / "repos" / "harness-repo" / "worktrees"
    knowledge_tdir = tmp_path / "repos" / "knowledge-repo" / "worktrees"
    harness_root = tmp_path / "checkouts" / "harness"
    knowledge_root = tmp_path / "checkouts" / "knowledge"
    for directory in (harness_tdir, knowledge_tdir, harness_root, knowledge_root):
        directory.mkdir(parents=True)

    # 1. Quoted key ("pair_role": harness) -> must fall back and be included.
    (harness_root / "wt-quoted").mkdir()
    (harness_tdir / "wt-quoted.yaml").write_text(
        "worktree_id: wt-quoted\n"
        "branch: worktree/wt-quoted\n"
        f"worktree_path: {harness_root / 'wt-quoted'}\n"
        "repo: harness-repo\n"
        "started_at: '2026-10-01T10:00:00'\n"
        "last_resumed_at: '2026-10-01T10:00:00'\n"
        "resume_count: 0\n"
        "status: finalized\n"
        "pair_id: p-quoted\n"
        '"pair_role": harness\n'
        "pair_kind: worktree\n"
        "pair_ref: host/knowledge-repo/wt-quoted-k\n",
        encoding="utf-8",
    )
    # 2. Indented top-level mapping -> must fall back and be included.
    (harness_root / "wt-indented").mkdir()
    (harness_tdir / "wt-indented.yaml").write_text(
        "  worktree_id: wt-indented\n"
        "  branch: worktree/wt-indented\n"
        f"  worktree_path: {harness_root / 'wt-indented'}\n"
        "  repo: harness-repo\n"
        "  started_at: '2026-10-01T10:00:00'\n"
        "  last_resumed_at: '2026-10-01T10:00:00'\n"
        "  resume_count: 0\n"
        "  status: finalized\n"
        "  pair_id: p-indented\n"
        "  pair_role: harness\n"
        "  pair_kind: worktree\n"
        "  pair_ref: host/knowledge-repo/wt-indented-k\n",
        encoding="utf-8",
    )
    # 3. Incomplete (opaque) dispatch_attempt mapping -> must fall back and stay included.
    (harness_root / "wt-opaque-dispatch").mkdir()
    (harness_tdir / "wt-opaque-dispatch.yaml").write_text(
        "worktree_id: wt-opaque-dispatch\n"
        "branch: worktree/wt-opaque-dispatch\n"
        f"worktree_path: {harness_root / 'wt-opaque-dispatch'}\n"
        "repo: harness-repo\n"
        "started_at: '2026-10-01T10:00:00'\n"
        "last_resumed_at: '2026-10-01T10:00:00'\n"
        "resume_count: 0\n"
        "status: active\n"
        "pair_id: p-opaque\n"
        "pair_role: harness\n"
        "pair_kind: worktree\n"
        "pair_ref: host/knowledge-repo/wt-opaque-dispatch-k\n"
        "dispatch_attempt:\n"
        "  note: incomplete-opaque\n"
        "prs:\n"
        "  - number: 42\n"
        "    url: https://github.com/example/repo/pull/42\n"
        "    state: open\n",
        encoding="utf-8",
    )
    # 4. Nonempty plain scalar wrapped across lines -> extant directory must not be skipped.
    wrapped_dir = harness_root / "wrapped target"
    wrapped_dir.mkdir()
    (harness_tdir / "wt-wrapped.yaml").write_text(
        "worktree_id: wt-wrapped\n"
        "branch: worktree/wt-wrapped\n"
        f"worktree_path: {harness_root / 'wrapped'}\n"
        "  target\n"
        "repo: harness-repo\n"
        "started_at: '2026-10-01T10:00:00'\n"
        "last_resumed_at: '2026-10-01T10:00:00'\n"
        "resume_count: 0\n"
        "status: finalized\n"
        "pair_id: p-wrapped\n"
        "pair_role: harness\n"
        "pair_kind: worktree\n"
        "pair_ref: host/knowledge-repo/wt-wrapped-k\n",
        encoding="utf-8",
    )

    monkeypatch.setattr("agent_worktrees.config.project_dir", lambda name: tmp_path / "repos" / name)

    unpaired = paired_cleanup_bulk.list_unpaired_cleanup_records(harness_tdir)
    assert [r.worktree_id for r in unpaired] == [
        "wt-indented", "wt-opaque-dispatch", "wt-quoted", "wt-wrapped",
    ]
    paired = paired_cleanup_bulk.list_paired_cleanup_candidates(harness_tdir)
    assert [r.worktree_id for r in paired] == [
        "wt-indented", "wt-opaque-dispatch", "wt-quoted", "wt-wrapped",
    ]

    # Mutating nested PR state on an unpaired candidate must not pollute record_cache.
    opaque_rec = next(r for r in unpaired if r.worktree_id == "wt-opaque-dispatch")
    assert opaque_rec.prs and opaque_rec.prs[0].state == "open"
    opaque_rec.prs[0].state = "merged"
    fresh = tracking.load_record(harness_tdir / "wt-opaque-dispatch.yaml")
    assert fresh.prs and fresh.prs[0].state == "open"


def test_fast_cleanup_scan_handles_ctrl_chars_cr_only_and_custom_checkout_dehydration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Control chars, CR-only YAML, and dehydrated custom-named checkouts
    (primary or companion) must fall back and never be silently omitted."""
    harness_tdir = tmp_path / "repos" / "harness-repo" / "worktrees"
    knowledge_tdir = tmp_path / "repos" / "knowledge-repo" / "worktrees"
    harness_root = tmp_path / "checkouts" / "harness"
    knowledge_root = tmp_path / "checkouts" / "knowledge"
    for directory in (harness_tdir, knowledge_tdir, harness_root, knowledge_root):
        directory.mkdir(parents=True)

    # 1. Illegal control character in pair_role (repaired by standard loader).
    (harness_root / "wt-ctrl").mkdir()
    (harness_tdir / "wt-ctrl.yaml").write_bytes((
        "worktree_id: wt-ctrl\n"
        "branch: worktree/wt-ctrl\n"
        f"worktree_path: {harness_root / 'wt-ctrl'}\n"
        "repo: harness-repo\n"
        "started_at: '2026-10-01T10:00:00'\n"
        "last_resumed_at: '2026-10-01T10:00:00'\n"
        "resume_count: 0\n"
        "status: finalized\n"
        "pair_id: p-ctrl\n"
        "pair_role: har\x07ness\n"
        "pair_kind: worktree\n"
        "pair_ref: host/knowledge-repo/wt-ctrl-k\n"
    ).encode("utf-8"))

    # 2. CR-only line endings.
    (harness_root / "wt-cr").mkdir()
    (harness_tdir / "wt-cr.yaml").write_bytes((
        "worktree_id: wt-cr\r"
        "branch: worktree/wt-cr\r"
        f"worktree_path: {harness_root / 'wt-cr'}\r"
        "repo: harness-repo\r"
        "started_at: '2026-10-01T10:00:00'\r"
        "last_resumed_at: '2026-10-01T10:00:00'\r"
        "resume_count: 0\r"
        "status: finalized\r"
        "pair_id: p-cr\r"
        "pair_role: harness\r"
        "pair_kind: worktree\r"
        "pair_ref: host/knowledge-repo/wt-cr-k\r"
    ).encode("utf-8"))

    # 3. Custom-named dehydrated primary checkout (.dehydrated/<worktree_id>.json).
    (harness_root / ".dehydrated").mkdir()
    (harness_root / ".dehydrated" / "wt-custom-pri.json").write_text(
        '{"stage": "dehydrated"}\n', encoding="utf-8",
    )
    tracking.save_record(tracking.WorktreeRecord(
        worktree_id="wt-custom-pri", branch="worktree/wt-custom-pri",
        worktree_path=str(harness_root / "custom-pri-dir"), repo="harness-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-cpri", pair_role="harness", pair_kind="worktree",
        pair_ref="host/knowledge-repo/wt-custom-pri-k",
    ), harness_tdir / "wt-custom-pri.yaml")
    tracking.save_record(tracking.WorktreeRecord(
        worktree_id="wt-custom-pri-k", branch="worktree/wt-custom-pri-k",
        worktree_path=str(knowledge_root / "wt-custom-pri-k"), repo="knowledge-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-cpri", pair_role="knowledge", pair_kind="worktree",
        pair_ref="host/harness-repo/wt-custom-pri",
    ), knowledge_tdir / "wt-custom-pri-k.yaml")

    # 4. Custom-named dehydrated companion checkout (.dehydrated/<sibling_id>.json).
    (knowledge_root / ".dehydrated").mkdir()
    (knowledge_root / ".dehydrated" / "wt-custom-sib-k.json").write_text(
        '{"stage": "dehydrated"}\n', encoding="utf-8",
    )
    tracking.save_record(tracking.WorktreeRecord(
        worktree_id="wt-custom-sib", branch="worktree/wt-custom-sib",
        worktree_path=str(harness_root / "wt-custom-sib"), repo="harness-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-csib", pair_role="harness", pair_kind="worktree",
        pair_ref="host/knowledge-repo/wt-custom-sib-k",
    ), harness_tdir / "wt-custom-sib.yaml")
    tracking.save_record(tracking.WorktreeRecord(
        worktree_id="wt-custom-sib-k", branch="worktree/wt-custom-sib-k",
        worktree_path=str(knowledge_root / "custom-sib-dir"), repo="knowledge-repo",
        machine="host", platform="windows", started_at="2026-10-01T10:00:00",
        last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
        completed_at="2026-10-01T11:00:00",
        pair_id="p-csib", pair_role="knowledge", pair_kind="worktree",
        pair_ref="host/harness-repo/wt-custom-sib",
    ), knowledge_tdir / "wt-custom-sib-k.yaml")

    monkeypatch.setattr("agent_worktrees.config.project_dir", lambda name: tmp_path / "repos" / name)
    expected = ["wt-cr", "wt-ctrl", "wt-custom-pri", "wt-custom-sib"]
    assert [r.worktree_id for r in paired_cleanup_bulk.list_unpaired_cleanup_records(harness_tdir)] == expected
    assert [r.worktree_id for r in paired_cleanup_bulk.list_paired_cleanup_candidates(harness_tdir)] == expected


def test_fast_cleanup_scan_indexes_nonempty_dehydration_catalog_once_per_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a nonempty .dehydrated/ catalog and many absent tombstones,
    catalog_index is consulted once per checkout parent rather than per tombstone,
    while still preserving claimed and unreadable catalog entries."""
    from agent_worktrees import checkout_hydration_catalog as catalog

    harness_tdir = tmp_path / "repos" / "harness-repo" / "worktrees"
    knowledge_tdir = tmp_path / "repos" / "knowledge-repo" / "worktrees"
    harness_root = tmp_path / "checkouts" / "harness"
    knowledge_root = tmp_path / "checkouts" / "knowledge"
    for directory in (harness_tdir, knowledge_tdir, harness_root, knowledge_root):
        directory.mkdir(parents=True)

    # Nonempty .dehydrated/ catalog holding an unrelated entry + one entry claiming wt-claimed.
    _write_valid_dehydration_entry(
        harness_root / "wt-unrelated",
        worktree_id="wt-unrelated",
        repo="harness-repo",
        branch="worktree/wt-unrelated",
        anchor=tmp_path / "anchor",
        head="a" * 40,
    )
    _write_valid_dehydration_entry(
        harness_root / "wt-claimed",
        worktree_id="wt-other-id",
        repo="harness-repo",
        branch="worktree/wt-other-id",
        anchor=tmp_path / "anchor",
        head="b" * 40,
    )

    for wid in [*(f"wt-tomb-{i}" for i in range(10)), "wt-claimed"]:
        tracking.save_record(tracking.WorktreeRecord(
            worktree_id=wid, branch=f"worktree/{wid}",
            worktree_path=str(harness_root / wid), repo="harness-repo",
            machine="host", platform="windows", started_at="2026-10-01T10:00:00",
            last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
            completed_at="2026-10-01T11:00:00",
            pair_id=f"p-{wid}", pair_role="harness", pair_kind="worktree",
            pair_ref=f"host/knowledge-repo/{wid}-k",
        ), harness_tdir / f"{wid}.yaml")
        tracking.save_record(tracking.WorktreeRecord(
            worktree_id=f"{wid}-k", branch=f"worktree/{wid}-k",
            worktree_path=str(knowledge_root / f"{wid}-k"), repo="knowledge-repo",
            machine="host", platform="windows", started_at="2026-10-01T10:00:00",
            last_resumed_at="2026-10-01T10:00:00", resume_count=0, title=None, status="finalized",
            completed_at="2026-10-01T11:00:00",
            pair_id=f"p-{wid}", pair_role="knowledge", pair_kind="worktree",
            pair_ref=f"host/harness-repo/{wid}",
        ), knowledge_tdir / f"{wid}-k.yaml")

    monkeypatch.setattr("agent_worktrees.config.project_dir", lambda name: tmp_path / "repos" / name)
    catalog_calls: list[Path] = []
    real_catalog_index = catalog.catalog_index

    def spy_catalog_index(root: str | Path, *, fresh: bool = False) -> catalog.CatalogIndex:
        catalog_calls.append(Path(root))
        return real_catalog_index(root, fresh=fresh)

    monkeypatch.setattr(paired_cleanup_bulk, "catalog_index", spy_catalog_index)

    paired = paired_cleanup_bulk.list_paired_cleanup_candidates(harness_tdir)
    assert [r.worktree_id for r in paired] == ["wt-claimed"]
    # Exactly 1 catalog_index call for harness_root across all 11 records (not 11).
    assert catalog_calls == [harness_root]


def test_fast_cleanup_scan_handles_comment_before_continuation_and_multiline_quoted_ignored_field(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A comment line between pair_role: and its indented value, and a multiline
    quoted scalar on an ignored field containing 'status: archived', must both
    fall back to the full YAML loader instead of silently omitting valid records."""
    harness_tdir = tmp_path / "repos" / "harness-repo" / "worktrees"
    knowledge_tdir = tmp_path / "repos" / "knowledge-repo" / "worktrees"
    harness_root = tmp_path / "checkouts" / "harness"
    for directory in (harness_tdir, knowledge_tdir, harness_root):
        directory.mkdir(parents=True)

    # 1. Comment-only line between pair_role: and indented value.
    (harness_root / "wt-comment-cont").mkdir()
    (harness_tdir / "wt-comment-cont.yaml").write_text(
        "worktree_id: wt-comment-cont\n"
        "branch: worktree/wt-comment-cont\n"
        f"worktree_path: {harness_root / 'wt-comment-cont'}\n"
        "repo: harness-repo\n"
        "started_at: '2026-10-01T10:00:00'\n"
        "last_resumed_at: '2026-10-01T10:00:00'\n"
        "resume_count: 0\n"
        "status: finalized\n"
        "pair_id: p-comment\n"
        "pair_role:\n"
        "# comment between key and value\n"
        "  harness\n"
        "pair_kind: worktree\n"
        "pair_ref: host/knowledge-repo/wt-comment-cont-k\n",
        encoding="utf-8",
    )

    # 2. Multiline single-quoted scalar on an ignored field whose continuation looks like status: archived.
    (harness_root / "wt-multi-quote").mkdir()
    (harness_tdir / "wt-multi-quote.yaml").write_text(
        "worktree_id: wt-multi-quote\n"
        "branch: worktree/wt-multi-quote\n"
        f"worktree_path: {harness_root / 'wt-multi-quote'}\n"
        "repo: harness-repo\n"
        "started_at: '2026-10-01T10:00:00'\n"
        "last_resumed_at: '2026-10-01T10:00:00'\n"
        "resume_count: 0\n"
        "summary: 'notes\n"
        "status: archived\n"
        "end: notes'\n"
        "status: active\n"
        "pair_id: p-multi\n"
        "pair_role: harness\n"
        "pair_kind: worktree\n"
        "pair_ref: host/knowledge-repo/wt-multi-quote-k\n",
        encoding="utf-8",
    )

    monkeypatch.setattr("agent_worktrees.config.project_dir", lambda name: tmp_path / "repos" / name)
    expected = ["wt-comment-cont", "wt-multi-quote"]
    assert [r.worktree_id for r in paired_cleanup_bulk.list_unpaired_cleanup_records(harness_tdir)] == expected
    assert [r.worktree_id for r in paired_cleanup_bulk.list_paired_cleanup_candidates(harness_tdir)] == expected






