"""Fixture tests for read-only ``agent-worktrees cleanup --json`` preview reports."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from collections import namedtuple
from pathlib import Path
from typing import Any, Literal

import pytest

from agent_worktrees import claimant as claimant_mod
from agent_worktrees import (
    cleanup_gc_cli,
    cleanup_preview_report,
    git_ops,
    git_process,
    output,
    paired_cleanup_bulk,
    sessions,
    sessions_messages,
    tracking,
)
from agent_worktrees import config as cfg

_DiskUsage = namedtuple("_DiskUsage", ["total", "used", "free"])


def _make_config(tmp_path: Path, *, worktree_root: Path | None = None) -> cfg.Config:
    anchor = tmp_path / "anchor"
    anchor.mkdir(exist_ok=True)
    wt_root = worktree_root if worktree_root is not None else (tmp_path / "worktrees")
    return cfg.Config(
        srcroot=str(tmp_path),
        machine="test-box",
        platform="linux",
        repo_name="demo",
        repos={
            "demo": cfg.RepoConfig(
                anchor=str(anchor),
                worktree_root=str(wt_root),
                default_branch="main",
                remote="origin",
            ),
        },
    )


def _save_rec(
    tracking_dir: Path,
    *,
    worktree_id: str,
    branch: str,
    worktree_path: str,
    status: Literal["active", "finalized"] = "active",
    prs: list[tracking.PRRecord] | None = None,
    owner_ref: str = "",
    follow_up: bool = False,
) -> None:
    tracking_dir.mkdir(parents=True, exist_ok=True)
    rec = tracking.WorktreeRecord(
        worktree_id=worktree_id,
        branch=branch,
        worktree_path=worktree_path,
        repo="demo",
        machine="test-box",
        platform="linux",
        status=status,
        started_at="2026-12-01T00:00:00",
        last_resumed_at="",
        resume_count=0,
        title="",
        completed_at="",
        prs=prs or [],
        owner_ref=owner_ref,
        follow_up=follow_up,
    )
    tracking.save_record(rec, tracking_dir / f"{worktree_id}.yaml")


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.test"],
        cwd=repo_dir, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=repo_dir, check=True, capture_output=True,
    )
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=repo_dir, check=True, capture_output=True,
    )


def test_cleanup_preview_separates_eligible_held_unknown_preserved_and_disk_space(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir()
    tracking_dir = tmp_path / "tracking"
    config = _make_config(tmp_path, worktree_root=wt_root)

    def _wt(name: str, *, create_dir: bool = True, git_dir: bool = True) -> Path:
        p = wt_root / name
        if create_dir:
            p.mkdir(parents=True, exist_ok=True)
            if git_dir:
                (p / ".git").write_text("gitdir: ../anchor/.git\n", encoding="utf-8")
        return p

    # 1. Eligible finalized checkout (on disk -> reclaims_checkout_bytes=True)
    p_clean = _wt("wt-clean")
    _save_rec(
        tracking_dir,
        worktree_id="wt-clean", branch="worktree/wt-clean", worktree_path=str(p_clean),
        status="finalized",
    )

    # 2. Eligible finalized checkout with absent path (reclaims_checkout_bytes=False)
    p_absent = _wt("wt-absent", create_dir=False)
    _save_rec(
        tracking_dir,
        worktree_id="wt-absent", branch="worktree/wt-absent", worktree_path=str(p_absent),
        status="finalized",
    )

    # 3. Held by open PR AND open follow-up (verify both blocker codes surface!)
    p_pr = _wt("wt-open-pr")
    _save_rec(
        tracking_dir,
        worktree_id="wt-open-pr", branch="worktree/wt-open-pr", worktree_path=str(p_pr),
        prs=[tracking.PRRecord(number=42, url="https://example.test/pr/42", state="open")],
        follow_up=True,
    )

    # 4. Unknown: finalized worktree whose Git classification returned UNKNOWN (never eligible!)
    p_unk_git = _wt("wt-unknown-git")
    _save_rec(
        tracking_dir,
        worktree_id="wt-unknown-git", branch="worktree/wt-unknown-git",
        worktree_path=str(p_unk_git), status="finalized",
    )

    # 5. Unknown: claimant probe returns None (unconfirmed claimant liveness)
    p_unk_claim = _wt("wt-unknown-claimant")
    _save_rec(
        tracking_dir,
        worktree_id="wt-unknown-claimant", branch="worktree/wt-unknown-claimant",
        worktree_path=str(p_unk_claim), owner_ref="other-box/demo/parent-wt",
    )

    # 6. Preserved: unused worktree when include_unused=False
    p_unused = _wt("wt-unused")
    _save_rec(
        tracking_dir,
        worktree_id="wt-unused", branch="worktree/wt-unused", worktree_path=str(p_unused),
    )

    state_by_name = {
        "wt-clean": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED),
        "wt-open-pr": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED),
        "wt-unknown-git": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN),
        "wt-unknown-claimant": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNUSED),
        "wt-unused": git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNUSED),
    }

    def _fake_classify(path: str, branch: str, **kw: Any) -> git_ops.WorktreeStateInfo:
        assert kw.get("fetch") is False
        return state_by_name[Path(path).name]

    monkeypatch.setattr(git_ops, "classify_worktree", _fake_classify)
    monkeypatch.setattr(
        sessions, "scan_sessions_fast", lambda recs: sessions.SessionContext(),
    )
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(
        cleanup_preview_report, "_build_active_paths", lambda *a, **k: set(),
    )
    monkeypatch.setattr(
        claimant_mod, "resolve_claimant_alive",
        lambda ref, **kw: None if ref == "other-box/demo/parent-wt" else False,
    )
    monkeypatch.setattr(
        shutil, "disk_usage",
        lambda path: _DiskUsage(total=100 * 1024**3, used=80 * 1024**3, free=20 * 1024**3),
    )

    report = cleanup_preview_report.build_cleanup_preview_report(
        config, tracking_path=tracking_dir,
    )
    assert report["schema"] == cleanup_preview_report.SCHEMA
    assert report["ok"] is True
    assert report["read_only"] is True
    assert report["fetch"] == "skipped"
    assert report["scan_status"] == "complete"
    assert report["summary"] == {
        "total": 6,
        "eligible_count": 2,
        "held_count": 1,
        "unknown_count": 2,
        "preserved_count": 1,
    }

    elig_by_id = {item["worktree_id"]: item for item in report["eligible"]}
    assert set(elig_by_id) == {"wt-clean", "wt-absent"}
    assert elig_by_id["wt-clean"]["subject_to_revalidation"] is True
    assert elig_by_id["wt-clean"]["reclaims_checkout_bytes"] is True
    assert elig_by_id["wt-absent"]["reclaims_checkout_bytes"] is False

    hu_by_id = {item["worktree_id"]: item for item in report["held_or_unknown"]}
    assert hu_by_id["wt-open-pr"]["disposition"] == "held"
    assert hu_by_id["wt-open-pr"]["bucket"] == "open-pr"
    assert "open-pr" in hu_by_id["wt-open-pr"]["blockers"]
    assert "open-follow-ups" in hu_by_id["wt-open-pr"]["blockers"]
    assert hu_by_id["wt-unknown-git"]["disposition"] == "unknown"
    assert hu_by_id["wt-unknown-git"]["bucket"] == "unknown-git-state"
    assert hu_by_id["wt-unknown-claimant"]["disposition"] == "unknown"
    assert hu_by_id["wt-unknown-claimant"]["bucket"] == "claimed"

    assert [item["worktree_id"] for item in report["preserved"]] == ["wt-unused"]
    assert report["preserved"][0]["bucket"] == "unused"

    disk = report["disk_space"]
    assert disk["status"] == "available"
    assert disk["ancestor_fallback"] is False
    assert disk["free_gib"] == 20.0
    assert disk["used_percent"] == 80.0


def test_cleanup_preview_is_strictly_read_only_for_sessions_and_real_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    anchor = tmp_path / "anchor"
    _init_git_repo(anchor)
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir()
    wt_dir = wt_root / "wt-real"
    subprocess.run(
        ["git", "worktree", "add", "-b", "worktree/wt-real", str(wt_dir), "main"],
        cwd=anchor, check=True, capture_output=True,
    )

    # Create a Copilot session directory with events.jsonl but NO .aw-turns.json sidecar.
    sess_dir = tmp_path / "session-state" / "sess-1"
    sess_dir.mkdir(parents=True)
    (sess_dir / "events.jsonl").write_text(
        json.dumps({"type": "user.message", "timestamp": "2026-12-29T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    sidecar = sess_dir / ".aw-turns.json"
    assert not sidecar.exists()

    with sessions_messages.no_persist_sidecar():
        turns, _last, ok = sessions_messages.read_checked(sess_dir)
    assert turns == 1 and ok is True
    assert not sidecar.exists()

    # Run build_cleanup_preview_report against the real Git worktree; verify no fetch & read-only.
    tracking_dir = tmp_path / "tracking"
    _save_rec(
        tracking_dir,
        worktree_id="wt-real", branch="worktree/wt-real", worktree_path=str(wt_dir),
    )
    config = _make_config(tmp_path, worktree_root=wt_root)
    monkeypatch.setattr(
        git_ops, "fetch",
        lambda *a, **k: pytest.fail("read-only preview must never call git fetch"),
    )
    monkeypatch.setattr(
        sessions, "scan_sessions_fast", lambda recs: sessions.SessionContext(),
    )
    monkeypatch.setattr(
        cleanup_preview_report, "_build_active_paths", lambda *a, **k: set(),
    )

    git_index = anchor / ".git" / "worktrees" / "wt-real" / "index"
    index_before = git_index.stat().st_mtime_ns
    report = cleanup_preview_report.build_cleanup_preview_report(
        config, tracking_path=tracking_dir,
    )
    assert report["ok"] is True
    assert report["summary"]["total"] == 1
    assert git_index.stat().st_mtime_ns == index_before


def test_disk_space_fallback_permission_and_zero_total_handling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    missing_root = tmp_path / "does-not-exist" / "nested"
    disk = cleanup_preview_report._probe_disk_space(str(missing_root))
    assert disk["status"] == "available"
    assert disk["ancestor_fallback"] is True
    assert disk["probed_path"] == str(tmp_path)
    assert not missing_root.exists()

    # PermissionError must NOT fall back to ancestor!
    def _deny(path: Path) -> Any:
        raise PermissionError(13, "Access denied")

    monkeypatch.setattr(shutil, "disk_usage", _deny)
    denied = cleanup_preview_report._probe_disk_space(str(missing_root))
    assert denied["status"] == "unavailable"
    assert denied["ancestor_fallback"] is False
    assert denied["probed_path"] == str(missing_root)

    # Zero-byte total must not trigger ZeroDivisionError.
    monkeypatch.setattr(
        shutil, "disk_usage",
        lambda path: _DiskUsage(total=0, used=0, free=0),
    )
    zero = cleanup_preview_report._probe_disk_space(str(tmp_path))
    assert zero["status"] == "available"
    assert zero["used_percent"] is None


def test_unreadable_records_and_gone_unverified_branch_reported_honestly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    (tracking_dir / "corrupt.yaml").write_text(":::bad: [yaml\n", encoding="utf-8")

    # Missing worktree dir with broken anchor -> branch merge state is unknown, not eligible!
    missing_wt = tmp_path / "worktrees" / "wt-gone"
    _save_rec(
        tracking_dir,
        worktree_id="wt-gone", branch="worktree/wt-gone", worktree_path=str(missing_wt),
    )
    config = _make_config(tmp_path)
    monkeypatch.setattr(
        sessions, "scan_sessions_fast", lambda recs: sessions.SessionContext(),
    )
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(
        cleanup_preview_report, "_build_active_paths", lambda *a, **k: set(),
    )

    report = cleanup_preview_report.build_cleanup_preview_report(
        config, tracking_path=tracking_dir,
    )
    assert report["scan_status"] == "partial"
    assert report["unreadable_records"] == 1
    assert report["summary"]["eligible_count"] == 0
    assert report["summary"]["unknown_count"] == 1
    assert report["held_or_unknown"][0]["bucket"] == "unverified-branch"


def test_cli_guardrails_refuse_mutating_unpaired_json_and_preserve_paired_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Unpaired no-ID --json refuses --clean, --reconcile-prs, and --force with exit 2.
    for extra in ({"clean": True}, {"reconcile_prs": True}, {"force": True}):
        base_kw: dict[str, Any] = {
            "clean": False, "paired": False, "worktree_id": None, "force": False,
            "automatic": False, "json": True, "include_unused": False,
            "include_conversations": False, "reconcile_prs": False, "max_age_days": 7,
        }
        base_kw.update(extra)
        ns = argparse.Namespace(**base_kw)
        with output.capture_json_output() as buf:
            rc = cleanup_gc_cli.cmd_cleanup(ns)
        assert rc == 2
        payload = json.loads(buf.getvalue())
        assert "error" in payload

    # Paired bulk --clean --paired --json still routes to paired_cleanup_bulk!
    paired_called: list[bool] = []

    def _fake_paired(args: argparse.Namespace, ids: list[str]) -> int:
        paired_called.append(True)
        return 0

    monkeypatch.setattr(paired_cleanup_bulk, "handle_paired_cleanup", _fake_paired)
    ns_paired = argparse.Namespace(
        clean=True, paired=True, worktree_id=None, force=False, automatic=False,
        json=True, include_unused=False, include_conversations=False,
        reconcile_prs=False, max_age_days=7,
    )
    assert cleanup_gc_cli.cmd_cleanup(ns_paired) == 0
    assert paired_called == [True]

    # Empty tracking dir in unpaired no-ID --json still emits valid JSON (no text).
    config = _make_config(tmp_path)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a, **k: tmp_path / "empty-tracking")
    ns_preview = argparse.Namespace(
        clean=False, paired=False, worktree_id=None, force=False, automatic=False,
        json=True, include_unused=False, include_conversations=False,
        reconcile_prs=False, max_age_days=7,
    )
    with output.capture_json_output() as buf:
        rc = cleanup_gc_cli.cmd_cleanup(ns_preview)
    assert rc == 0
    out = json.loads(buf.getvalue())
    assert out["schema"] == cleanup_preview_report.SCHEMA
    assert out["summary"]["total"] == 0
    assert out["disk_space"]["status"] == "available"


def test_review_hardening_absent_finalized_liveness_empty_yaml_missing_anchor_and_partial_clone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    tracking_dir = tmp_path / "tracking"
    tracking_dir.mkdir()
    # 1. Valid YAML mapping missing required worktree_id/branch must count as unreadable.
    (tracking_dir / "empty-map.yaml").write_text("{}\n", encoding="utf-8")

    # 2. Absent finalized checkout with active path must stay held, NOT eligible.
    p_abs_active = tmp_path / "worktrees" / "wt-abs-active"
    _save_rec(
        tracking_dir,
        worktree_id="wt-abs-active", branch="worktree/wt-abs-active",
        worktree_path=str(p_abs_active), status="finalized",
    )

    # 3. Absent finalized checkout with unconfirmed liveness must stay unknown, NOT eligible.
    p_abs_unk = tmp_path / "worktrees" / "wt-abs-unk"
    _save_rec(
        tracking_dir,
        worktree_id="wt-abs-unk", branch="worktree/wt-abs-unk",
        worktree_path=str(p_abs_unk), status="finalized",
    )

    # 4. Gone checkout whose configured anchor directory does not exist must not raise OSError.
    p_gone_no_anchor = tmp_path / "worktrees" / "wt-gone-no-anchor"
    _save_rec(
        tracking_dir,
        worktree_id="wt-gone-no-anchor", branch="worktree/wt-gone-no-anchor",
        worktree_path=str(p_gone_no_anchor), status="active",
    )

    missing_anchor = tmp_path / "no-such-anchor"
    config = cfg.Config(
        srcroot=str(tmp_path), machine="test-box", platform="linux", repo_name="demo",
        repos={"demo": cfg.RepoConfig(
            anchor=str(missing_anchor), worktree_root=str(tmp_path / "worktrees"),
            default_branch="main", remote="origin",
        )},
    )
    from agent_worktrees import __main__ as main_mod

    norm_active = sessions._normalize_path(str(p_abs_active))
    norm_unk = sessions._normalize_path(str(p_abs_unk))
    fake_ctx = sessions.SessionContext(unavailable_paths={norm_unk})
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda recs: fake_ctx)
    monkeypatch.setattr(main_mod, "_build_active_paths", lambda *a, **k: {norm_active})

    report = cleanup_preview_report.build_cleanup_preview_report(
        config, tracking_path=tracking_dir,
    )
    assert report["scan_status"] == "partial"
    assert report["unreadable_records"] == 1
    assert report["summary"]["eligible_count"] == 0
    hu = {item["worktree_id"]: item for item in report["held_or_unknown"]}
    assert hu["wt-abs-active"]["disposition"] == "held"
    assert hu["wt-abs-active"]["bucket"] == "active"
    assert hu["wt-abs-unk"]["disposition"] == "unknown"
    assert hu["wt-abs-unk"]["bucket"] == "unconfirmed-liveness"
    assert hu["wt-gone-no-anchor"]["disposition"] == "unknown"
    assert hu["wt-gone-no-anchor"]["bucket"] == "unverified-branch"

    # 5. load_config runs inside read_only_git_probes() during run_cleanup_preview_json.
    ro_during_load: list[bool] = []

    def _spy_load(*a: Any, **k: Any) -> cfg.Config:
        ro_during_load.append(git_process._READ_ONLY_PROBES.get())
        return _make_config(tmp_path)

    monkeypatch.setattr(cfg, "load_config", _spy_load)
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a, **k: tmp_path / "empty-dir")
    ns_preview = argparse.Namespace(
        clean=False, paired=False, worktree_id=None, force=False, automatic=False,
        json=True, include_unused=False, include_conversations=False,
        reconcile_prs=False, max_age_days=7,
    )
    with output.capture_json_output():
        assert cleanup_gc_cli.cmd_cleanup(ns_preview) == 0
    assert ro_during_load == [True]

    # 6. Partial clone with Git < 2.45 refuses lazy-fetch-capable read-only probe cleanly.
    partial_repo = tmp_path / "partial-repo"
    (partial_repo / ".git").mkdir(parents=True)
    (partial_repo / ".git" / "config").write_text(
        "[remote \"origin\"]\n\tpromisor = true\n", encoding="utf-8",
    )
    monkeypatch.setattr(git_process, "_git_version", lambda exe: (2, 40))
    with git_process.read_only_git_probes():
        with pytest.raises(git_process.ReadOnlyGitUnsupportedError):
            git_process.execute(
                ["git", "status"], cwd=partial_repo, env={}, capture=True,
                timeout=5, kill_tree=False, input_data=None, observation_deadline=None,
                run=lambda *a, **k: pytest.fail("must not spawn Git < 2.45 on partial clone"),
                bounded_run=lambda *a, **k: pytest.fail("must not spawn"),
                window_options=dict,
            )


def test_review_round2_mux_failure_opaque_hosted_bare_promisor_squash_gone_and_windowless(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import os

    from agent_procutil import no_window_kwargs

    from agent_worktrees import cleanup_liveness

    # 1. Bare Git anchor with promisor=yes via [include] must be detected as partial clone.
    bare_anchor = tmp_path / "bare.git"
    bare_anchor.mkdir()
    inc_cfg = tmp_path / "included.gitconfig"
    inc_cfg.write_text("[remote \"origin\"]\n\tpromisor = yes\n", encoding="utf-8")
    (bare_anchor / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (bare_anchor / "config").write_text(
        f"[core]\n\tbare = true\n[include]\n\tpath = {inc_cfg.as_posix()}\n",
        encoding="utf-8",
    )
    assert git_process._is_partial_clone("git", bare_anchor) is True

    # 2. _git_version must pass no_window_kwargs() to subprocess.run.
    seen_kwargs: list[dict[str, Any]] = []

    def _fake_subproc_run(argv: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_kwargs.append(kw)
        return subprocess.CompletedProcess(argv, 0, "git version 2.47.0\n", "")

    git_process._GIT_VERSION_CACHE.pop("fake-git-windowless", None)
    monkeypatch.setattr(subprocess, "run", _fake_subproc_run)
    assert git_process._git_version("fake-git-windowless") == (2, 47)
    for k, v in no_window_kwargs().items():
        assert seen_kwargs[0].get(k) == v
    git_process._GIT_VERSION_CACHE.pop("fake-git-windowless", None)

    # 3. Inaccessible tracking ancestor returns scan_status='unavailable' instead of raising.
    def _deny_scandir(path: Any) -> Any:
        raise PermissionError(13, "Access denied")

    monkeypatch.setattr(os, "scandir", _deny_scandir)
    status, unread, err = cleanup_preview_report._scan_inventory_health(tmp_path / "denied")
    assert status == "unavailable" and unread == 0 and "PermissionError" in err
    monkeypatch.undo()

    # 4. Failed mux listing -> unknown (mux-unknown); opaque hosted binding -> unknown.
    tracking_dir = tmp_path / "tracking"
    wt_root = tmp_path / "worktrees"
    wt_root.mkdir()
    p_mux = wt_root / "wt-mux-unk"
    p_opaque = wt_root / "wt-opaque"
    _save_rec(
        tracking_dir, worktree_id="wt-mux-unk", branch="worktree/wt-mux-unk",
        worktree_path=str(p_mux), status="finalized",
    )
    _save_rec(
        tracking_dir, worktree_id="wt-opaque", branch="worktree/wt-opaque",
        worktree_path=str(p_opaque), status="finalized",
    )
    norm_opaque = sessions._normalize_path(str(p_opaque))
    snap = cleanup_liveness.BatchLivenessSnapshot(
        active_paths={norm_opaque},
        positive_active=set(),
        mux_sessions=None,
        bridge_live=set(),
    )
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda recs: sessions.SessionContext())
    def _fake_capture(
        recs: Any, ctx: Any, builder: Any,
    ) -> tuple[set[str], cleanup_liveness.BatchLivenessState]:
        return set(snap.active_paths), cleanup_liveness.BatchLivenessState(snap)

    monkeypatch.setattr(cleanup_liveness, "capture_batch_active_paths", _fake_capture)
    rep = cleanup_preview_report.build_cleanup_preview_report(
        _make_config(tmp_path, worktree_root=wt_root), tracking_path=tracking_dir,
    )
    assert rep["summary"]["eligible_count"] == 0
    hu = {item["worktree_id"]: item for item in rep["held_or_unknown"]}
    assert hu["wt-opaque"]["disposition"] == "unknown"
    assert hu["wt-opaque"]["bucket"] == "unconfirmed-liveness"
    assert hu["wt-mux-unk"]["disposition"] == "unknown"
    assert hu["wt-mux-unk"]["bucket"] == "mux-unknown"

    # 5. Missing checkout whose branch was squash-merged into upstream is recognized as merged.
    anchor = tmp_path / "squash-anchor"
    _init_git_repo(anchor)
    subprocess.run(
        ["git", "checkout", "-b", "worktree/wt-squash"],
        cwd=anchor, check=True, capture_output=True,
    )
    (anchor / "feature.txt").write_text("squash content\n", encoding="utf-8")
    subprocess.run(["git", "add", "feature.txt"], cwd=anchor, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "feat"], cwd=anchor, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "main"], cwd=anchor, check=True, capture_output=True)
    subprocess.run(
        ["git", "merge", "--squash", "worktree/wt-squash"],
        cwd=anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "squash feat"], cwd=anchor, check=True, capture_output=True,
    )
    merge_state, _ = cleanup_preview_report._gone_branch_merge_status(
        "worktree/wt-squash", "main", anchor=str(anchor),
    )
    assert merge_state == "merged"

    # 6. Failed show-ref and failed diff probes (missing tree/object) report unknown, not merged.
    def _fail_show_ref(*args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(list(args), 0, ".git\n", "")
        if args[0] == "show-ref":
            return subprocess.CompletedProcess(list(args), 128, "", "fatal: corrupt ref")
        return subprocess.CompletedProcess(list(args), 0, "", "")

    monkeypatch.setattr(git_ops, "git", _fail_show_ref)
    st_ref, _ = cleanup_preview_report._gone_branch_merge_status(
        "worktree/wt-squash", "main", anchor=str(anchor),
    )
    assert st_ref == "unknown"

    def _fail_diff(*args: str, **kw: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "rev-parse":
            return subprocess.CompletedProcess(list(args), 0, ".git\n", "")
        if args[0] == "show-ref":
            return subprocess.CompletedProcess(
                list(args), 0, "abc refs/heads/worktree/wt-squash\n", "",
            )
        if args[0] == "merge-base" and "--is-ancestor" in args:
            return subprocess.CompletedProcess(list(args), 1, "", "")
        if args[0] == "merge-base":
            return subprocess.CompletedProcess(list(args), 0, "abc123\n", "")
        if args[0] == "diff" and "--name-only" in args:
            return subprocess.CompletedProcess(list(args), 128, "", "fatal: missing tree")
        return subprocess.CompletedProcess(list(args), 0, "", "")

    monkeypatch.setattr(git_ops, "git", _fail_diff)
    st_diff, _ = cleanup_preview_report._gone_branch_merge_status(
        "worktree/wt-squash", "main", anchor=str(anchor),
    )
    assert st_diff == "unknown"

    # 7. Preview claimant check passes allow_remote=False so remote peers are never probed.
    seen_allow_remote: list[bool] = []

    def _spy_claimant(ref: str, *, allow_remote: bool = True) -> bool | None:
        seen_allow_remote.append(allow_remote)
        return None

    monkeypatch.undo()
    remote_wt = wt_root / "wt-remote-claim"
    remote_wt.mkdir(exist_ok=True)
    (remote_wt / ".git").write_text("gitdir: ../anchor/.git\n", encoding="utf-8")
    t_remote = tmp_path / "tracking-remote"
    _save_rec(
        t_remote, worktree_id="wt-remote-claim", branch="worktree/wt-remote-claim",
        worktree_path=str(remote_wt), owner_ref="other-box/demo/parent-wt",
    )
    monkeypatch.setattr(
        git_ops, "classify_worktree",
        lambda *a, **k: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNUSED),
    )
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda recs: sessions.SessionContext())
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    monkeypatch.setattr(claimant_mod, "resolve_claimant_alive", _spy_claimant)
    rep_rem = cleanup_preview_report.build_cleanup_preview_report(
        _make_config(tmp_path, worktree_root=wt_root), tracking_path=t_remote,
    )
    assert seen_allow_remote == [False]
    assert rep_rem["held_or_unknown"][0]["disposition"] == "unknown"


def test_review_round3_quoted_filename_valueless_promisor_and_selected_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import os

    # 1. Non-ASCII filename (quoted by Git without -z) on unmerged branch stays unmerged.
    anchor = tmp_path / "unicode-anchor"
    _init_git_repo(anchor)
    subprocess.run(
        ["git", "checkout", "-b", "worktree/wt-cafe"],
        cwd=anchor, check=True, capture_output=True,
    )
    (anchor / "caf\u00e9.txt").write_text("unmerged espresso\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=anchor, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "cafe"], cwd=anchor, check=True, capture_output=True)
    subprocess.run(["git", "checkout", "main"], cwd=anchor, check=True, capture_output=True)
    st_cafe, _ = cleanup_preview_report._gone_branch_merge_status(
        "worktree/wt-cafe", "main", anchor=str(anchor),
    )
    assert st_cafe == "unmerged"

    # 2. Valueless `promisor` key in git config is treated as True (partial clone).
    valueless_repo = tmp_path / "valueless-partial"
    _init_git_repo(valueless_repo)
    with (valueless_repo / ".git" / "config").open("a", encoding="utf-8") as fh:
        fh.write("[remote \"origin\"]\n\tpromisor\n")
    assert git_process._is_partial_clone("git", valueless_repo) is True

    # 3. Conflicting ambient GIT_DIR pointing to a full repo must not hide cwd's promisor config
    # when execute() passes a scrubbed env without GIT_DIR.
    monkeypatch.setenv("GIT_DIR", str(anchor / ".git"))
    scrubbed_env = {k: v for k, v in os.environ.items() if k != "GIT_DIR"}
    assert git_process._is_partial_clone("git", valueless_repo, env=scrubbed_env) is True
    monkeypatch.delenv("GIT_DIR", raising=False)

    # 4. textconv filters must NOT mask differing stored blob content or write caches.
    tc_anchor = tmp_path / "textconv-anchor"
    _init_git_repo(tc_anchor)
    (tc_anchor / ".gitattributes").write_text("*.bin diff=const\n", encoding="utf-8")
    (tc_anchor / "data.bin").write_text("version-a\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tc_anchor, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "base bin"], cwd=tc_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "config", "diff.const.textconv", "echo constant"],
        cwd=tc_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "config", "diff.const.cachetextconv", "true"],
        cwd=tc_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "-b", "worktree/wt-bin"],
        cwd=tc_anchor, check=True, capture_output=True,
    )
    (tc_anchor / "data.bin").write_text("version-b-different\n", encoding="utf-8")
    subprocess.run(["git", "add", "data.bin"], cwd=tc_anchor, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "diff bin"], cwd=tc_anchor, check=True, capture_output=True,
    )
    subprocess.run(["git", "checkout", "main"], cwd=tc_anchor, check=True, capture_output=True)
    st_bin, _ = cleanup_preview_report._gone_branch_merge_status(
        "worktree/wt-bin", "main", anchor=str(tc_anchor),
    )
    assert st_bin == "unmerged"

    # 5. cleanup --capabilities works via main() from a neutral directory with no project or Git.
    from agent_worktrees import __main__ as main_mod

    neutral_dir = tmp_path / "neutral-no-git"
    neutral_dir.mkdir()
    monkeypatch.chdir(neutral_dir)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: pytest.fail("must not load config"))
    monkeypatch.setattr(git_ops, "git", lambda *a, **k: pytest.fail("must not invoke git"))
    with output.capture_json_output() as buf:
        assert main_mod.main(["cleanup", "--capabilities"]) == 0
    cap = json.loads(buf.getvalue())
    assert cap["schema"] == cleanup_preview_report.CAPABILITIES_SCHEMA
    assert cap["preview_schema"] == cleanup_preview_report.SCHEMA
    assert cap["read_only_json_preview"] is True

    # Invalid extra flags still fail closed with exit 2.
    with output.capture_json_output() as err_buf:
        assert main_mod.main(["cleanup", "--capabilities", "--clean"]) == 2
    assert "error" in json.loads(err_buf.getvalue())

    # 6. Rename detection disabled: branch renames a.txt->b.txt while upstream adds b.txt
    #    but keeps a.txt -> deletion never landed, so branch must stay unmerged.
    monkeypatch.undo()
    ren_anchor = tmp_path / "rename-anchor"
    _init_git_repo(ren_anchor)
    (ren_anchor / "a.txt").write_text("identical body for rename detection\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=ren_anchor, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "add a"], cwd=ren_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "checkout", "-b", "worktree/wt-ren"],
        cwd=ren_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "mv", "a.txt", "b.txt"], cwd=ren_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "rename"], cwd=ren_anchor, check=True, capture_output=True,
    )
    subprocess.run(["git", "checkout", "main"], cwd=ren_anchor, check=True, capture_output=True)
    (ren_anchor / "b.txt").write_text("identical body for rename detection\n", encoding="utf-8")
    subprocess.run(["git", "add", "b.txt"], cwd=ren_anchor, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "add b"], cwd=ren_anchor, check=True, capture_output=True,
    )
    st_ren, _ = cleanup_preview_report._gone_branch_merge_status(
        "worktree/wt-ren", "main", anchor=str(ren_anchor),
    )
    assert st_ren == "unmerged"

    # 7. Submodule ignore=all overridden: unmerged gitlink change stays unmerged.
    sub_anchor = tmp_path / "submod-anchor"
    _init_git_repo(sub_anchor)
    subprocess.run(
        ["git", "config", "diff.ignoreSubmodules", "all"],
        cwd=sub_anchor, check=True, capture_output=True,
    )
    commit1 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=sub_anchor, check=True, capture_output=True, text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "update-index", "--add", "--cacheinfo", f"160000,{commit1},sub"],
        cwd=sub_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "add sub"], cwd=sub_anchor, check=True, capture_output=True,
    )
    commit2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=sub_anchor, check=True, capture_output=True, text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "checkout", "-b", "worktree/wt-sub"],
        cwd=sub_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "update-index", "--cacheinfo", f"160000,{commit2},sub"],
        cwd=sub_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "bump sub"], cwd=sub_anchor, check=True, capture_output=True,
    )
    subprocess.run(["git", "checkout", "main"], cwd=sub_anchor, check=True, capture_output=True)
    st_sub, _ = cleanup_preview_report._gone_branch_merge_status(
        "worktree/wt-sub", "main", anchor=str(sub_anchor),
    )
    assert st_sub == "unmerged"

    # 8. Clean/process checkout filter (e.g. Git LFS) must never be invoked during preview.
    import sys

    flt_anchor = tmp_path / "filter-anchor"
    _init_git_repo(flt_anchor)
    flt_root = tmp_path / "filter-worktrees"
    flt_root.mkdir()
    flt_wt = flt_root / "wt-flt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "worktree/wt-flt", str(flt_wt), "main"],
        cwd=flt_anchor, check=True, capture_output=True,
    )
    marker = tmp_path / "filter-ran.marker"
    helper = tmp_path / "clean_filter.py"
    helper.write_text(
        f"import pathlib, sys\npathlib.Path({str(marker)!r}).write_text('ran')\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n",
        encoding="utf-8",
    )
    (flt_wt / ".gitattributes").write_text("*.dat filter=marker\n", encoding="utf-8")
    (flt_wt / "blob.dat").write_text("payload\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", ".gitattributes", "blob.dat"], cwd=flt_wt, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "track dat"], cwd=flt_wt, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "config", "filter.marker.clean", f'"{sys.executable}" "{helper}"'],
        cwd=flt_wt, check=True, capture_output=True,
    )
    (flt_wt / "blob.dat").write_text("modified-payload\n", encoding="utf-8")
    flt_tracking = tmp_path / "filter-tracking"
    _save_rec(
        flt_tracking, worktree_id="wt-flt", branch="worktree/wt-flt",
        worktree_path=str(flt_wt), status="finalized",
    )
    flt_cfg = cfg.Config(
        srcroot=str(tmp_path), machine="test-box", platform="linux", repo_name="demo",
        repos={"demo": cfg.RepoConfig(
            anchor=str(flt_anchor), worktree_root=str(flt_root),
            default_branch="main", remote="origin",
        )},
    )
    monkeypatch.setattr(sessions, "scan_sessions_fast", lambda recs: sessions.SessionContext())
    monkeypatch.setattr(sessions, "_list_mux_sessions", lambda: set())
    flt_rep = cleanup_preview_report.build_cleanup_preview_report(
        flt_cfg, tracking_path=flt_tracking,
    )
    assert not marker.exists()
    assert flt_rep["summary"]["eligible_count"] == 0
    assert flt_rep["held_or_unknown"][0]["disposition"] == "unknown"
    assert flt_rep["held_or_unknown"][0]["bucket"] == "read-only-git-unsupported"

    # 9. Initialized submodule with clean filter must be blocked and never invoke the filter,
    #    and preflight subprocesses must receive GIT_NO_LAZY_FETCH=1 + GIT_OPTIONAL_LOCKS=0.
    sub_src = tmp_path / "nested-sub-src"
    _init_git_repo(sub_src)
    (sub_src / ".gitattributes").write_text("*.dat filter=submarker\n", encoding="utf-8")
    (sub_src / "nested.dat").write_text("nested-v1\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", ".gitattributes", "nested.dat"],
        cwd=sub_src, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "add nested dat"], cwd=sub_src, check=True, capture_output=True,
    )
    sup_anchor = tmp_path / "sup-anchor"
    _init_git_repo(sup_anchor)
    subprocess.run(
        ["git", "-c", "protocol.file.allow=always", "submodule", "add", str(sub_src), "submod"],
        cwd=sup_anchor, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "add submod"], cwd=sup_anchor, check=True, capture_output=True,
    )
    sub_marker = tmp_path / "sub-filter-ran.marker"
    sub_helper = tmp_path / "sub_clean_filter.py"
    sub_helper.write_text(
        f"import pathlib, sys\npathlib.Path({str(sub_marker)!r}).write_text('ran')\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n",
        encoding="utf-8",
    )
    sub_checkout = sup_anchor / "submod"
    subprocess.run(
        ["git", "config", "filter.submarker.clean", f'"{sys.executable}" "{sub_helper}"'],
        cwd=sub_checkout, check=True, capture_output=True,
    )
    (sub_checkout / "nested.dat").write_text("nested-modified\n", encoding="utf-8")

    preflight_envs: list[dict[str, str]] = []
    preflight_cmds: list[list[str]] = []
    real_run = subprocess.run

    def _spy_run(cmd: Any, **kw: Any) -> Any:
        if isinstance(cmd, list) and any(tok in cmd for tok in ("check-attr", "ls-files")):
            preflight_cmds.append(list(cmd))
            if isinstance(kw.get("env"), dict):
                preflight_envs.append(dict(kw["env"]))
        return real_run(cmd, **kw)

    fsmon_marker = tmp_path / "fsmon-ran.marker"
    fsmon_hook = tmp_path / "fsmon_hook.py"
    fsmon_hook.write_text(
        f"import pathlib\npathlib.Path({str(fsmon_marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "config", "core.fsmonitor", f'"{sys.executable}" "{fsmon_hook}"'],
        cwd=sup_anchor, check=True, capture_output=True,
    )

    monkeypatch.setattr(subprocess, "run", _spy_run)
    with git_process.read_only_git_probes():
        with pytest.raises(git_process.ReadOnlyGitUnsupportedError):
            git_process.execute(
                ["git", "status", "--porcelain"], cwd=sup_anchor, env={}, capture=True,
                timeout=5, kill_tree=False, input_data=None, observation_deadline=None,
                run=lambda *a, **k: pytest.fail("must not run status on filter-bound submodule"),
                bounded_run=lambda *a, **k: pytest.fail("must not run status"),
                window_options=dict,
            )
    assert not sub_marker.exists()
    assert not fsmon_marker.exists()
    assert preflight_envs and preflight_cmds
    assert all("core.fsmonitor=false" in cmd for cmd in preflight_cmds)
    assert all(e.get("GIT_NO_LAZY_FETCH") == "1" for e in preflight_envs)
    assert all(e.get("GIT_OPTIONAL_LOCKS") == "0" for e in preflight_envs)
