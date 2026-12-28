"""Local reconciliation for ambiguous legacy creating/publishing PR attempts."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import config as cfg
from agent_worktrees import finalize, finalize_open_pr_gate, finalize_ref, git_ops, pr_authority
from agent_worktrees import pr_creation_cancel, pr_creation_reconcile as reconcile
from agent_worktrees import pr_creation_state as state
from agent_worktrees import pr_ops, pr_publish, providers, tracking

pytestmark = pytest.mark.contract("agent_worktrees.pr_publish.publication_state")

_Fixture = tuple[cfg.Config, str, Path, Path, Path, tracking.WorktreeRecord, Any]


@pytest.fixture
def publishing_reservation(pr_repo: tuple[cfg.Config, str, Path, Path], monkeypatch: pytest.MonkeyPatch) -> _Fixture:
    config, wid, wt, remote = pr_repo
    host_platform = "windows" if os.name == "nt" else "linux"
    config = replace(config, platform=host_platform, repos={
        config.repo_name: replace(
            config.default_repo, pr=replace(config.default_repo.pr, provider="github"),
        ),
    })
    old_tracking_dir = cfg.tracking_dir()
    ledger_dir = cfg.project_dir(config.repo_name) / "worktrees"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    for item in old_tracking_dir.iterdir():
        dest = ledger_dir / item.name
        if item.is_file() and not dest.exists():
            shutil.copy2(item, dest)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: ledger_dir)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "example/repo")
    snapshot = pr_publish._remote_snapshot

    def synthetic_destination(remote_name: str, *, cwd: str) -> Any:
        fetch, urls, _destination = snapshot(remote_name, cwd=cwd)
        return fetch, urls, pr_publish.PushTarget(
            remote_name, "example/repo", "github.com/example/repo",
        )

    monkeypatch.setattr(pr_publish, "_remote_snapshot", synthetic_destination)
    real_rebase = git_ops.rebase
    monkeypatch.setattr(git_ops, "rebase", lambda *a, **k: False)
    failed = pr_ops.create_pr(wid, config, title="Example contribution", open_pr=False)
    assert not failed["success"] and "genuine conflicts" in failed["error"]
    monkeypatch.setattr(git_ops, "rebase", real_rebase)

    # Land worktree source on remote default branch and enter legacy publishing phase
    # with no prepared push fields or provider number (#13279 deadlock shape).
    default_branch = config.default_repo.default_branch
    git_ops.git("push", "origin", f"HEAD:refs/heads/{default_branch}", cwd=str(wt))
    git_ops.git(
        "fetch", "--no-tags", "origin",
        f"+refs/heads/{default_branch}:refs/remotes/origin/{default_branch}",
        cwd=str(wt),
    )

    path = cfg.tracking_dir() / f"{wid}.yaml"
    record = tracking.load_record(path)
    assert record.pr is not None
    assert state.reserved(record.pr, record)
    record.pr.creation = {**record.pr.creation, "phase": "publishing"}
    record.pr.pr_revision += 1
    tracking.save_record(record)
    record = tracking.load_record(path)

    provider = SimpleNamespace(
        authority_endpoint=lambda *a: "github.com",
        find_pull_by_head=lambda *a, **k: None,
        confirm_no_pull_by_head_v1=lambda *a, **k: True,
    )
    monkeypatch.setattr(providers, "get_provider", lambda *a: provider)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *a: "")
    return config, wid, wt, remote, path, record, provider


def run_reconcile(publishing_reservation: _Fixture, **overrides: Any) -> dict[str, Any]:
    config, wid, _wt, _remote, _path, record, _provider = publishing_reservation
    assert record.pr is not None
    options: dict[str, Any] = dict(
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Source landed via follow-up PR; no provider PR exists for stale publishing attempt",
        confirm=True,
    )
    options.update(overrides)
    return reconcile.reconcile_creation(wid, config, **options)


def test_deadlock_before_reconciliation_and_unblocked_after(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    config, wid, wt, _remote, path, record, _provider = publishing_reservation
    assert record.pr is not None
    # Never-started cancellation refuses publishing attempts, and finalize refuses live creating PR.
    cancelled = pr_creation_cancel.cancel_creation(
        wid, config,
        creation_id=record.pr.pr_id, expected_revision=record.pr.pr_revision,
        reason="Attempted cancel", confirm=True,
    )
    assert not cancelled["success"]
    assert not finalize_open_pr_gate.assert_no_live_pr(record, config, wid)

    # pr-status advertises reconciliation contract alongside cancellation contract.
    status = pr_ops.pr_status(wid, all_prs=True, live=False, config=config)
    assert status["creation_reconciliation_contract"] == reconcile.CONTRACT
    assert status["creation_cancellation_contract"] == state.CONTRACT

    # CLI reconciliation retires only the selected attempt and preserves unknown outcome.
    capfd.readouterr()
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "test-reconcile-session")
    args = cli.build_parser().parse_args([
        "pr-reconcile-creation", wid,
        "--creation", record.pr.pr_id,
        "--expected-revision", str(record.pr.pr_revision),
        "--reason", "Source already landed; no provider PR exists",
        "--confirm", "--json",
    ])
    from agent_worktrees.pr_state_cli import cmd_pr_reconcile_creation
    assert cmd_pr_reconcile_creation(args) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["success"] is True
    assert payload["contract"] == reconcile.CONTRACT
    assert payload["creation_reconciled"] is True
    assert payload["already_reconciled"] is False
    assert payload["publication_outcome"] == "unknown"
    assert payload["provider_closed"] is False
    assert payload["claim_released"] is False
    assert payload["state"] == "abandoned"

    fresh = tracking.load_record(path)
    retired_pr = fresh.prs[0]
    assert reconcile.retired(retired_pr)
    assert not state.cancelled(retired_pr)
    assert retired_pr.creation["phase"] == "publishing"
    assert retired_pr.creation["recovery_outcome"] == "unknown"
    assert retired_pr.creation["recovery_actor"] == "test-reconcile-session"
    assert retired_pr.branch == record.pr.branch
    assert retired_pr.number is None and retired_pr.url == ""
    assert not fresh.has_live_pr()
    assert finalize_open_pr_gate.assert_no_live_pr(fresh, config, wid)
    assert finalize_open_pr_gate._pr_entry_merge_status(retired_pr, config.default_repo) is False
    assert finalize._pr_finalize_precondition(
        fresh, config.default_repo, str(wt), config.default_repo.anchor,
    )[0] is True


@pytest.mark.parametrize("gate", ["none", "dirty", "child", "other-pr"])
def test_ordinary_finalization_keeps_all_other_gates(
    publishing_reservation: _Fixture, gate: str, git_only_mux: None,
) -> None:
    config, wid, wt, _remote, path, _record, _provider = publishing_reservation
    assert run_reconcile(publishing_reservation)["success"]
    record = tracking.load_record(path)
    if gate == "dirty":
        (wt / "uncommitted.txt").write_text("Retain this file\n", encoding="utf-8")
    elif gate == "child":
        record.resources.append(tracking.ResourceClaim(
            kind="worktree", ref="test/ext/child", state="active", created_at=tracking._now_iso(),
        ))
        tracking.save_record(record)
    elif gate == "other-pr":
        record.prs.append(tracking.PRRecord(
            state="open", branch="pr/other", repo="example/repo", provider="github", number=42,
        ))
        tracking.save_record(record)
    result = finalize.validate_and_finalize(wid, config)
    assert result is (gate == "none")
    if gate != "none":
        assert wt.is_dir()
        assert tracking.load_record(path).status == "active"


def test_two_stale_reservations_reconcile_independently(publishing_reservation: _Fixture) -> None:
    config, wid, _wt, _remote, path, record, _provider = publishing_reservation
    assert record.pr is not None
    second = replace(
        record.pr, pr_id="second-stale-attempt", branch="pr/second-stale",
        pr_revision=2,
    )
    second.creation = {**record.pr.creation}
    second.creation["binding"] = state._binding(second)
    record.prs.append(second)
    tracking.save_record(record)
    record = tracking.load_record(path)

    first_res = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.prs[0].pr_id, expected_revision=record.prs[0].pr_revision,
        reason="Retire first stale attempt", confirm=True,
    )
    assert first_res["success"], first_res
    mid = tracking.load_record(path)
    assert reconcile.retired(mid.prs[0])
    assert mid.has_live_pr()
    active_mid = mid.active_pr()
    assert active_mid is not None and active_mid.pr_id == "second-stale-attempt"

    second_res = reconcile.reconcile_creation(
        wid, config,
        creation_id=mid.prs[1].pr_id, expected_revision=mid.prs[1].pr_revision,
        reason="Retire second stale attempt", confirm=True,
    )
    assert second_res["success"], second_res
    done = tracking.load_record(path)
    assert reconcile.retired(done.prs[1])
    assert not done.has_live_pr()


def test_idempotent_repeat_and_mismatched_confirmation_refusal(publishing_reservation: _Fixture) -> None:
    first = run_reconcile(publishing_reservation)
    assert first["success"], first
    path = publishing_reservation[4]
    saved = path.read_bytes()
    again = run_reconcile(publishing_reservation)
    assert again["success"] and again["already_reconciled"] is True
    assert path.read_bytes() == saved
    assert not run_reconcile(publishing_reservation, reason="Different reason")["success"]
    assert not run_reconcile(publishing_reservation, expected_revision=first["pr_revision"])["success"]


@pytest.mark.parametrize("confirm,reason", [(False, "Stale attempt"), (False, ""), (True, "   ")])
def test_unconfirmed_or_blank_reason_performs_no_io(
    monkeypatch: pytest.MonkeyPatch, confirm: bool, reason: str,
) -> None:
    monkeypatch.setattr(tracking, "load_record", lambda *a: pytest.fail("record read"))
    monkeypatch.setattr(providers, "get_provider", lambda *a: pytest.fail("provider read"))
    result = reconcile.reconcile_creation(
        "example", cast(cfg.Config, SimpleNamespace()), creation_id="attempt", expected_revision=2,
        reason=reason, confirm=confirm,
    )
    assert not result["success"]
    assert result.get("needs_confirm", False) == bool(reason.strip() and not confirm)


def test_refuses_when_provider_finds_existing_pr(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = SimpleNamespace(
        authority_endpoint=lambda *a: "github.com",
        find_pull_by_head=lambda *a, **k: SimpleNamespace(number=42, state="open"),
        confirm_no_pull_by_head_v1=lambda *a, **k: False,
    )
    monkeypatch.setattr(providers, "get_provider", lambda *a: provider)
    res = run_reconcile(publishing_reservation)
    assert not res["success"]
    assert "PR #42" in res["error"]


def test_refuses_on_provider_error_or_unconfirmed_absence(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise providers.ProviderError("rate limited")

    monkeypatch.setattr(providers, "get_provider", lambda *a: SimpleNamespace(
        authority_endpoint=lambda *a: "github.com",
        find_pull_by_head=boom,
        confirm_no_pull_by_head_v1=lambda *a, **k: True,
    ))
    assert not run_reconcile(publishing_reservation)["success"]

    monkeypatch.setattr(providers, "get_provider", lambda *a: SimpleNamespace(
        authority_endpoint=lambda *a: "github.com",
        find_pull_by_head=lambda *a, **k: None,
        confirm_no_pull_by_head_v1=lambda *a, **k: False,
    ))
    assert not run_reconcile(publishing_reservation)["success"]


def test_refuses_when_source_dirty_or_unlanded(publishing_reservation: _Fixture) -> None:
    _config, _wid, wt, _remote, _path, _record, _provider = publishing_reservation
    dirty_file = Path(wt) / "uncommitted.txt"
    dirty_file.write_text("wip\n", encoding="utf-8")
    dirty_res = run_reconcile(publishing_reservation)
    assert not dirty_res["success"]
    assert "uncommitted or untracked" in dirty_res["error"]

    git_ops.git("add", "uncommitted.txt", cwd=str(wt))
    git_ops.git("commit", "-m", "unlanded wip", cwd=str(wt))
    unlanded_res = run_reconcile(publishing_reservation)
    assert not unlanded_res["success"]
    assert "not yet landed" in unlanded_res["error"]


def test_refuses_when_remote_or_local_pr_branch_exists(publishing_reservation: _Fixture) -> None:
    _config, _wid, wt, _remote, _path, record, _provider = publishing_reservation
    assert record.pr is not None
    git_ops.git("branch", record.pr.branch, cwd=str(wt))
    local_res = run_reconcile(publishing_reservation)
    assert not local_res["success"]
    assert "Local PR-head absence" in local_res["error"]

    git_ops.git("push", "origin", f"{record.pr.branch}:refs/heads/{record.pr.branch}", cwd=str(wt))
    git_ops.git("branch", "-D", record.pr.branch, cwd=str(wt))
    remote_res = run_reconcile(publishing_reservation)
    assert not remote_res["success"]
    assert "remote PR head still exists" in remote_res["error"]


def test_refuses_reserved_prepared_or_owner_mismatched_attempts(publishing_reservation: _Fixture) -> None:
    _config, _wid, _wt, _remote, path, record, _provider = publishing_reservation
    assert record.pr is not None
    # Reserved attempts belong to cancel-creation.
    record.pr.creation = {**record.pr.creation, "phase": "reserved"}
    tracking.save_record(record)
    res_reserved = run_reconcile(publishing_reservation)
    assert not res_reserved["success"]
    assert "cancel-creation" in res_reserved["error"]

    # Prepared first-push attempts retain retry contract rather than legacy retirement.
    record.pr.creation = {
        **record.pr.creation, "phase": "publishing",
        "push_head": "a" * 40, "push_source": "worktree/x",
        "push_base": "b" * 40, "push_binding": "c" * 64,
    }
    tracking.save_record(record)
    assert not run_reconcile(publishing_reservation)["success"]

    # Mismatched owner refuses even when binding digest is internally consistent.
    record.pr.creation = {
        k: v for k, v in record.pr.creation.items() if k in state._RESERVATION_KEYS
    }
    record.pr.creation["owner"] = "0" * 64
    record.pr.creation["binding"] = state._binding(record.pr)
    tracking.save_record(record)
    assert not run_reconcile(publishing_reservation)["success"]


def test_refuses_source_movement_during_observation(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _config, _wid, wt, _remote, _path, _record, _provider = publishing_reservation
    moved = False

    def move_head(*a: Any, **k: Any) -> bool:
        nonlocal moved
        if not moved:
            moved = True
            f = Path(wt) / "late.txt"
            f.write_text("late\n", encoding="utf-8")
            git_ops.git("add", "late.txt", cwd=str(wt))
            git_ops.git("commit", "-m", "late commit", cwd=str(wt))
        return True

    monkeypatch.setattr(providers, "get_provider", lambda *a: SimpleNamespace(
        authority_endpoint=lambda *a: "github.com",
        find_pull_by_head=lambda *a, **k: None,
        confirm_no_pull_by_head_v1=move_head,
    ))
    res = run_reconcile(publishing_reservation)
    assert not res["success"]
    assert "changed during observation" in res["error"]


def test_dry_run_previews_without_mutating_ledger(
    publishing_reservation: _Fixture, capfd: pytest.CaptureFixture[str],
) -> None:
    config, wid, wt, _remote, path, record, _provider = publishing_reservation
    assert record.pr is not None
    before = path.read_bytes()
    capfd.readouterr()
    args = cli.build_parser().parse_args([
        "pr-reconcile-creation", wid,
        "--creation", record.pr.pr_id,
        "--expected-revision", str(record.pr.pr_revision),
        "--reason", "Preview stale retirement",
        "--dry-run", "--json",
    ])
    from agent_worktrees.pr_state_cli import cmd_pr_reconcile_creation
    assert cmd_pr_reconcile_creation(args) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["success"] is True
    assert payload["dry_run"] is True
    assert payload["would_reconcile"] is True
    assert payload["proposed_state"] == "abandoned"
    assert payload["publication_outcome"] == "unknown"
    assert "creation_reconciled" not in payload
    assert path.read_bytes() == before

    # --dry-run and --confirm cannot be combined.
    both = run_reconcile(publishing_reservation, confirm=True, dry_run=True)
    assert not both["success"]
    assert path.read_bytes() == before

    # --dry-run still runs real eligibility/source validation (e.g., dirty checkout refuses).
    (Path(wt) / "dirty.txt").write_text("wip\n", encoding="utf-8")
    dirty_preview = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert not dirty_preview["success"]
    assert "uncommitted or untracked" in dirty_preview["error"]


def test_landing_check_ignores_inherited_git_dir_and_work_tree(
    publishing_reservation: _Fixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = tmp_path / "unrelated-repo"
    other.mkdir()
    git_ops.git("init", cwd=str(other))
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    res = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert res["success"] is True and res["would_reconcile"] is True


def test_subprocess_timeout_returns_structured_refusal(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow_git(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(["git", "status"], 30.0)

    monkeypatch.setattr(reconcile, "_git", slow_git)
    res = run_reconcile(publishing_reservation)
    assert res["success"] is False
    assert "timed out" in res["error"]


def test_untracked_files_detected_when_show_untracked_files_disabled(
    publishing_reservation: _Fixture,
) -> None:
    _config, _wid, wt, _remote, path, _record, _provider = publishing_reservation
    git_ops.git("config", "status.showUntrackedFiles", "no", cwd=str(wt))
    (Path(wt) / "hidden_untracked.py").write_text("print('keep')\n", encoding="utf-8")
    before = path.read_bytes()

    preview = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert preview["success"] is False
    assert "uncommitted or untracked" in preview["error"]

    confirmed = run_reconcile(publishing_reservation, confirm=True, dry_run=False)
    assert confirmed["success"] is False
    assert "uncommitted or untracked" in confirmed["error"]
    assert path.read_bytes() == before


def test_landing_git_checks_use_bounded_owned_execution_and_handle_timeout(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_bounded: list[tuple[list[str], float | None, bool]] = []
    real_execute = cast(Any, getattr(git_ops, "_execute_git"))

    def spy_execute(command: list[str], **kwargs: Any) -> Any:
        observed_bounded.append((command, kwargs.get("timeout"), bool(kwargs.get("kill_tree"))))
        return real_execute(command, **kwargs)

    monkeypatch.setattr(git_ops, "_execute_git", spy_execute)
    preview = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert preview["success"] is True and preview["would_reconcile"] is True
    landing_calls = [
        entry for entry in observed_bounded
        if any(tok in ("show-ref", "merge-base") for tok in entry[0])
    ]
    assert landing_calls
    assert all(timeout is not None and timeout > 0 and kill_tree for _cmd, timeout, kill_tree in landing_calls)

    # A timeout inside finalize_ref.landing returns a structured refusal rather than crashing.
    def timeout_in_landing(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(["git", "merge-base"], 30.0)

    monkeypatch.setattr(finalize_ref, "landing", timeout_in_landing)
    timed_out = run_reconcile(publishing_reservation)
    assert timed_out["success"] is False
    assert "timed out" in timed_out["error"]


def test_provider_reads_share_acquisition_deadline_and_refuse_on_slow_provider(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.providers.github import GitHubProvider

    observed_timeouts: list[float] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        timeout = float(kwargs["timeout"])
        observed_timeouts.append(timeout)
        return subprocess.CompletedProcess(cmd, 0, "[]", "")

    monkeypatch.setattr(providers, "get_provider", lambda *a: GitHubProvider())
    monkeypatch.setattr(subprocess, "run", fake_run)
    preview = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert preview["success"] is True and preview["would_reconcile"] is True
    assert len(observed_timeouts) == 2
    assert all(0 < t <= reconcile._RECONCILE_BUDGET_SECONDS for t in observed_timeouts)

    # A slow provider that exceeds the remaining budget refuses cleanly instead of waiting 120s.
    monkeypatch.setattr(reconcile, "_RECONCILE_BUDGET_SECONDS", 0.05)

    def slow_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", slow_run)
    slow_res = run_reconcile(publishing_reservation)
    assert slow_res["success"] is False
    assert "timed out" in slow_res["error"] or "failed" in slow_res["error"]


def test_status_probe_overrides_submodule_ignore_settings(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_args: list[tuple[str, ...]] = []
    real_git = reconcile._git

    def spy_git(cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        seen_args.append(args)
        return real_git(cwd, *args, check=check)

    monkeypatch.setattr(reconcile, "_git", spy_git)
    res = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert res["success"] is True and res["would_reconcile"] is True
    status_calls = [args for args in seen_args if args and args[0] == "status"]
    assert status_calls
    assert all(
        "--untracked-files=normal" in args and "--ignore-submodules=none" in args
        for args in status_calls
    )


def test_refuses_when_upstream_rewritten_leaving_stale_tracking_ref(
    publishing_reservation: _Fixture,
) -> None:
    config, _wid, wt, remote, path, _record, _provider = publishing_reservation
    default_branch = config.default_repo.default_branch
    parent_sha = git_ops.git("rev-parse", "HEAD~1", cwd=str(wt)).stdout.strip()
    # Rewrite the bare remote default branch backward WITHOUT updating local refs/remotes/origin/*.
    git_ops.git("--git-dir", str(remote), "update-ref", f"refs/heads/{default_branch}", parent_sha)
    before = path.read_bytes()

    preview = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert preview["success"] is False
    assert "stale relative to the live remote head" in preview["error"]

    confirmed = run_reconcile(publishing_reservation, confirm=True, dry_run=False)
    assert confirmed["success"] is False
    assert "stale relative to the live remote head" in confirmed["error"]
    assert path.read_bytes() == before


def test_landing_check_ignores_git_replacement_refs(
    publishing_reservation: _Fixture,
) -> None:
    _config, _wid, wt, _remote, path, _record, _provider = publishing_reservation
    landed_sha = git_ops.git("rev-parse", "HEAD", cwd=str(wt)).stdout.strip()
    (Path(wt) / "unlanded_secret.txt").write_text("unlanded\n", encoding="utf-8")
    git_ops.git("add", "unlanded_secret.txt", cwd=str(wt))
    git_ops.git("commit", "-m", "unlanded commit", cwd=str(wt))
    unlanded_sha = git_ops.git("rev-parse", "HEAD", cwd=str(wt)).stdout.strip()
    # Forge a local replacement ref mapping the unlanded HEAD to the landed upstream commit.
    git_ops.git("replace", unlanded_sha, landed_sha, cwd=str(wt))
    before = path.read_bytes()

    preview = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert preview["success"] is False
    assert "not yet landed" in preview["error"]

    confirmed = run_reconcile(publishing_reservation, confirm=True, dry_run=False)
    assert confirmed["success"] is False
    assert "not yet landed" in confirmed["error"]
    assert path.read_bytes() == before


def test_lock_waits_are_clamped_to_shared_deadline(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_timeouts: dict[str, list[float | None]] = {
        "guard": [], "metadata": [], "publish": [],
    }
    real_guard = pr_authority.guard
    real_metadata = pr_publish.metadata_lock
    real_lock_file = cast(Any, getattr(pr_publish, "_lock_publish_file"))

    def spy_guard(*, timeout: float | None = None) -> Any:
        observed_timeouts["guard"].append(timeout)
        return real_guard(timeout=timeout)

    def spy_metadata(worktree_id: str, *, project: str | None = None, timeout: float | None = None) -> Any:
        observed_timeouts["metadata"].append(timeout)
        return real_metadata(worktree_id, project=project, timeout=timeout)

    def spy_lock_file(fh: Any, *, timeout: float) -> None:
        observed_timeouts["publish"].append(timeout)
        real_lock_file(fh, timeout=timeout)

    monkeypatch.setattr(pr_authority, "guard", spy_guard)
    monkeypatch.setattr(pr_publish, "metadata_lock", spy_metadata)
    monkeypatch.setattr(pr_publish, "_lock_publish_file", spy_lock_file)

    res = run_reconcile(publishing_reservation, confirm=True, dry_run=False)
    assert res["success"] is True
    assert observed_timeouts["guard"]
    outer_guard = observed_timeouts["guard"][0]
    assert outer_guard is not None and 0 < outer_guard <= reconcile._RECONCILE_BUDGET_SECONDS + 1e-3
    for name in ("metadata", "publish"):
        values = observed_timeouts[name]
        assert values, f"expected {name} lock call"
        assert all(
            v is not None and 0 < v <= reconcile._RECONCILE_BUDGET_SECONDS + 1e-3 for v in values
        ), f"{name}: {values}"

    # Contended lock fails fast under a short budget instead of stalling for 53 minutes.
    monkeypatch.setattr(reconcile, "_RECONCILE_BUDGET_SECONDS", 0.05)

    def busy_metadata(*args: Any, **kwargs: Any) -> Any:
        assert kwargs["timeout"] is not None and kwargs["timeout"] <= 0.06
        raise TimeoutError("metadata lock busy")

    monkeypatch.setattr(pr_publish, "metadata_lock", busy_metadata)
    contended = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert contended["success"] is False
    assert "metadata lock busy" in contended["error"]


def test_allows_already_tracked_terminal_sibling_pr_and_refuses_untracked_or_mismatched(
    publishing_reservation: _Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_worktrees.providers.github import GitHubProvider

    _config, _wid, _wt, _remote, path, record, _provider = publishing_reservation
    assert record.pr is not None
    # Add an already-merged sibling PR on the exact same head branch (reused branch name).
    merged_sibling = tracking.PRRecord(
        pr_id="prior-merged-sibling",
        state="merged",
        branch=record.pr.branch,
        repo=record.pr.repo,
        provider=record.pr.provider,
        number=4071,
        url="https://github.com/example/repo/pull/4071",
        head_sha="a" * 40,
        opened_at="2026-11-03T23:13:19",
        closed_at="2026-11-03T23:19:31",
    )
    record.prs.insert(0, merged_sibling)
    tracking.save_record(record)

    gh_rows: list[dict[str, Any]] = [
        {
            "number": 4071,
            "state": "closed",
            "merged_at": "2026-11-04T07:17:00Z",
            "url": "https://github.com/example/repo/pull/4071",
            "base": {"repo": {"full_name": "example/repo"}},
            "head": {"ref": record.pr.branch},
        },
    ]

    list_state = ["MERGED"]

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "list" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0,
                json.dumps([{
                    "number": 4071, "url": "https://github.com/example/repo/pull/4071",
                    "state": list_state[0], "headRefOid": "a" * 40, "baseRefName": "master",
                }]),
                "",
            )
        return subprocess.CompletedProcess(cmd, 0, json.dumps(gh_rows), "")

    monkeypatch.setattr(providers, "get_provider", lambda *a: GitHubProvider())
    monkeypatch.setattr(subprocess, "run", fake_run)

    # Preview and confirmed reconciliation succeed when only the tracked merged sibling exists.
    preview = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert preview["success"] is True and preview["would_reconcile"] is True

    # Adding an untracked PR alongside the known merged sibling must refuse.
    gh_rows.append({
        "number": 4099, "state": "closed", "merged_at": None,
        "base": {"repo": {"full_name": "example/repo"}}, "head": {"ref": record.pr.branch},
    })
    assert run_reconcile(publishing_reservation, confirm=False, dry_run=True)["success"] is False

    # Mismatched terminal state (closed without merged_at when tracked as merged) must refuse.
    gh_rows[:] = [{
        "number": 4071, "state": "closed", "merged_at": None,
        "base": {"repo": {"full_name": "example/repo"}}, "head": {"ref": record.pr.branch},
    }]
    assert run_reconcile(publishing_reservation, confirm=False, dry_run=True)["success"] is False

    # Closed sibling with omitted merged_at key must reach confirm_only_known_terminal and refuse.
    record.prs[0].state = "closed"
    tracking.save_record(record)
    list_state[0] = "CLOSED"
    gh_rows[:] = [{
        "number": 4071, "state": "closed",
        "base": {"repo": {"full_name": "example/repo"}}, "head": {"ref": record.pr.branch},
    }]
    missing_key_res = run_reconcile(publishing_reservation, confirm=False, dry_run=True)
    assert missing_key_res["success"] is False
    assert "absence is not confirmed" in missing_key_res["error"]

    # Explicit merged_at=None for the closed sibling succeeds.
    gh_rows[:] = [{
        "number": 4071, "state": "closed", "merged_at": None,
        "base": {"repo": {"full_name": "example/repo"}}, "head": {"ref": record.pr.branch},
    }]
    assert run_reconcile(publishing_reservation, confirm=False, dry_run=True)["success"] is True

    # Cross-host sibling URL (different provider host) must never exempt a PR on this host.
    record.prs[0].state = "merged"
    record.prs[0].url = "https://ghe.internal.example/example/repo/pull/4071"
    tracking.save_record(record)
    list_state[0] = "MERGED"
    gh_rows[:] = [{
        "number": 4071, "state": "closed", "merged_at": "2026-11-04T07:17:00Z",
        "base": {"repo": {"full_name": "example/repo"}}, "head": {"ref": record.pr.branch},
    }]
    assert run_reconcile(publishing_reservation, confirm=False, dry_run=True)["success"] is False

    # Restoring exact same-host merged sibling allows confirmed retirement while preserving #4071.
    record.prs[0].url = "https://github.com/example/repo/pull/4071"
    tracking.save_record(record)
    confirmed = run_reconcile(publishing_reservation, confirm=True, dry_run=False)
    assert confirmed["success"] is True and confirmed["creation_reconciled"] is True
    fresh = tracking.load_record(path)
    assert fresh.prs[0].number == 4071 and fresh.prs[0].state == "merged"
    assert reconcile.retired(fresh.prs[1])


def _create_pushed_only_attempt(
    pr_repo: tuple[cfg.Config, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    *,
    land_independently: bool = True,
) -> tuple[cfg.Config, str, Path, Path, Path, tracking.WorktreeRecord, str]:
    """Produce a real pushed-only unnumbered publishing record (branch pushed, PR open failed)."""
    config, wid, wt, remote = pr_repo
    host_platform = "windows" if os.name == "nt" else "linux"
    config = replace(config, platform=host_platform, repos={
        config.repo_name: replace(
            config.default_repo,
            pr=replace(
                config.default_repo.pr,
                provider="github",
                auto_open=True,
                head_scheme="refspec",
            ),
        ),
    })
    old_tracking_dir = cfg.tracking_dir()
    ledger_dir = cfg.project_dir(config.repo_name) / "worktrees"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    for item in old_tracking_dir.iterdir():
        dest = ledger_dir / item.name
        if item.is_file() and not dest.exists():
            shutil.copy2(item, dest)
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: ledger_dir)
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: config)
    monkeypatch.setattr(git_ops, "remote_slug", lambda *a, **k: "example/repo")
    monkeypatch.setattr(finalize, "_warn_of_codespace_claims_for_worktree", lambda *a, **k: None)
    snapshot = pr_publish._remote_snapshot

    def synthetic_destination(remote_name: str, *, cwd: str) -> Any:
        fetch, urls, _destination = snapshot(remote_name, cwd=cwd)
        return fetch, urls, pr_publish.PushTarget(
            remote_name, "example/repo", "github.com/example/repo",
        )

    monkeypatch.setattr(pr_publish, "_remote_snapshot", synthetic_destination)

    def fail_create_pull(*_args: Any, **_kwargs: Any) -> Any:
        raise providers.ProviderError("simulated post-push provider failure")

    failing_provider = SimpleNamespace(
        authority_endpoint=lambda *a: "github.com",
        create_pull=fail_create_pull,
        find_pull_by_head=lambda *a, **k: None,
        confirm_no_pull_by_head_v1=lambda *a, **k: True,
        get_repo_policy=lambda *a, **k: SimpleNamespace(supported=False),
    )
    monkeypatch.setattr(providers, "get_provider", lambda *a: failing_provider)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *a: "")

    created = pr_ops.create_pr(wid, config, title="Pushed only contribution", open_pr=True)
    assert created["success"] is True
    assert created["pr_opened"] is False
    assert "pr_open_error" in created

    path = cfg.tracking_dir() / f"{wid}.yaml"
    record = tracking.load_record(path)
    assert record.pr is not None
    pushed_sha = record.pr.head_sha
    assert pushed_sha and record.pr.number is None and record.pr.url == ""
    assert record.pr.creation["phase"] == "publishing"
    assert "push_head" in record.pr.creation and "push_binding" in record.pr.creation
    assert not any(c.kind == "pr" for c in record.resources)

    if land_independently:
        # Independently land equivalent work on default branch via a distinct squash commit,
        # leaving the pushed remote PR branch and retained checkout intact.
        default_branch = config.default_repo.default_branch
        base_sha = git_ops.git("rev-parse", f"origin/{default_branch}", cwd=str(wt)).stdout.strip()
        tree_sha = git_ops.git("rev-parse", f"{pushed_sha}^{{tree}}", cwd=str(wt)).stdout.strip()
        landed_sha = git_ops.git(
            "-c", "user.name=Reviewer", "-c", "user.email=reviewer@example.test",
            "commit-tree", "--no-gpg-sign", tree_sha, "-p", base_sha,
            "-m", "Independent reviewed PR landing", cwd=str(wt),
        ).stdout.strip()
        git_ops.git("push", "origin", f"{landed_sha}:refs/heads/{default_branch}", cwd=str(wt))
        git_ops.git(
            "fetch", "--no-tags", "origin",
            f"+refs/heads/{default_branch}:refs/remotes/origin/{default_branch}",
            cwd=str(wt),
        )
    return config, wid, wt, remote, path, tracking.load_record(path), pushed_sha


def test_pushed_only_publishing_preview_reconcile_and_idempotency(
    pr_repo: tuple[cfg.Config, str, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, remote, path, record, pushed_sha = _create_pushed_only_attempt(pr_repo, monkeypatch)
    assert record.pr is not None
    pr_branch = record.pr.branch

    # Dry-run preview qualifies without mutating ledger or remote branch.
    before_bytes = path.read_bytes()
    preview = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Content landed via independent reviewed PR; no provider PR opened",
        confirm=False,
        dry_run=True,
    )
    assert preview["success"] is True, preview
    assert preview["dry_run"] is True
    assert preview["would_reconcile"] is True
    assert preview["publication_outcome"] == "pushed-only"
    assert preview["remote_branch_preserved"] is True
    assert preview["proposed_state"] == "abandoned"
    assert path.read_bytes() == before_bytes

    # Confirmed reconciliation retires the incomplete creation while preserving remote branch & checkout.
    confirmed = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Content landed via independent reviewed PR; no provider PR opened",
        confirm=True,
    )
    assert confirmed["success"] is True, confirmed
    assert confirmed["creation_reconciled"] is True
    assert confirmed["already_reconciled"] is False
    assert confirmed["publication_outcome"] == "pushed-only"
    assert confirmed["remote_branch_preserved"] is True
    assert confirmed["provider_closed"] is False
    assert confirmed["claim_released"] is False
    assert confirmed["state"] == "abandoned"

    # Idempotent repeat preserves the exact persisted record.
    saved = path.read_bytes()
    again = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Content landed via independent reviewed PR; no provider PR opened",
        confirm=True,
    )
    assert again["success"] is True and again["already_reconciled"] is True
    assert again["publication_outcome"] == "pushed-only"
    assert path.read_bytes() == saved

    # Remote branch, retained checkout, and history remain preserved; no PR number invented.
    fresh = tracking.load_record(path)
    retired_pr = fresh.prs[0]
    assert reconcile.retired(retired_pr)
    assert retired_pr.creation["recovery_outcome"] == "pushed-only"
    assert retired_pr.number is None and retired_pr.url == ""
    remote_tip = git_ops.git(
        "--git-dir", str(remote), "rev-parse", f"refs/heads/{pr_branch}",
    ).stdout.strip()
    assert remote_tip == pushed_sha
    assert wt.is_dir() and git_ops.git("rev-parse", "HEAD", cwd=str(wt)).stdout.strip() == pushed_sha


def test_pushed_only_retained_finalization_refuses_before_and_succeeds_after_reconcile(
    pr_repo: tuple[cfg.Config, str, Path, Path], monkeypatch: pytest.MonkeyPatch, git_only_mux: None,
) -> None:
    config, wid, wt, remote, path, record, pushed_sha = _create_pushed_only_attempt(pr_repo, monkeypatch)
    assert record.pr is not None
    pr_branch = record.pr.branch

    # Before reconciliation: retained finalization refuses on the unnumbered publishing record.
    assert not finalize_open_pr_gate.assert_no_live_pr(record, config, wid)
    assert finalize.validate_and_finalize(wid, config, retain_checkout=True) is False
    assert tracking.load_record(path).status == "active"

    confirmed = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Content landed via independent reviewed PR; no provider PR opened",
        confirm=True,
    )
    assert confirmed["success"] is True, confirmed

    # After reconciliation: retained finalization succeeds and preserves checkout + remote branch.
    fresh = tracking.load_record(path)
    assert finalize_open_pr_gate.assert_no_live_pr(fresh, config, wid)
    assert finalize.validate_and_finalize(wid, config, retain_checkout=True) is True
    finalized = tracking.load_record(path)
    assert finalized.status == "finalized"
    assert wt.is_dir()
    assert git_ops.git("--git-dir", str(remote), "rev-parse", f"refs/heads/{pr_branch}").stdout.strip() == pushed_sha


def test_pushed_only_finalize_refuses_post_reconciliation_commits_on_checkout_or_snapshot(
    pr_repo: tuple[cfg.Config, str, Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, wid, wt, _remote, path, record, pushed_sha = _create_pushed_only_attempt(pr_repo, monkeypatch)
    assert record.pr is not None
    pr_branch = record.pr.branch
    default_branch = config.default_repo.default_branch
    upstream = f"refs/remotes/origin/{default_branch}"

    confirmed = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Landed independently",
        confirm=True,
    )
    assert confirmed["success"] is True, confirmed
    fresh = tracking.load_record(path)

    # 1. A post-reconciliation empty commit on the retained checkout leaves the tree matching
    # upstream, but must still refuse finalization because unpublished history was added.
    git_ops.git("commit", "--allow-empty", "-m", "post-reconcile note", cwd=str(wt))
    ok, _err = finalize._pr_finalize_precondition(
        fresh, config.default_repo, str(wt), config.default_repo.anchor,
    )
    assert ok is False

    # Restore checkout back to recovery_head so only the snapshot branch carries extra history.
    git_ops.git("reset", "--hard", pushed_sha, cwd=str(wt))
    git_ops.git("branch", pr_branch, pushed_sha, cwd=str(wt))
    assert reconcile.retired_pushed_only_landed(fresh.prs[0], upstream, str(wt)) is True
    # A terminal sibling sharing the retired branch is also exempted while the branch stays at pushed_sha.
    fresh.prs.insert(0, tracking.PRRecord(
        pr_id="prior-closed-sibling", state="closed", branch=pr_branch,
        repo=fresh.prs[0].repo, provider=fresh.prs[0].provider, number=4100,
    ))
    assert finalize_open_pr_gate.other_pr_branches_unreachable_from_upstream(fresh, upstream, cwd=str(wt)) is False

    # 2. A post-reconciliation empty commit on the retired PR snapshot branch must fail
    # retired_pushed_only_landed and refuse finalization.
    extra_tip = git_ops.git(
        "-c", "user.name=Test", "-c", "user.email=test@example.test",
        "commit-tree", "--no-gpg-sign", f"{pushed_sha}^{{tree}}", "-p", pushed_sha,
        "-m", "extra snapshot commit", cwd=str(wt),
    ).stdout.strip()
    git_ops.git("update-ref", f"refs/heads/{pr_branch}", extra_tip, cwd=str(wt))
    assert reconcile.retired_pushed_only_landed(fresh.prs[1], upstream, str(wt)) is False
    ok_snap, _err_snap = finalize._pr_finalize_precondition(
        fresh, config.default_repo, str(wt), config.default_repo.anchor,
    )
    assert ok_snap is False


@pytest.mark.parametrize("failure_mode", [
    "provider-unavailable",
    "provider-open-pr",
    "identity-changed",
    "remote-tip-moved",
    "remote-branch-missing",
    "unique-unmerged-checkout",
    "unique-unmerged-pushed-branch",
])
def test_pushed_only_reconciliation_refuses_unsafe_or_unverified_cases(
    pr_repo: tuple[cfg.Config, str, Path, Path], monkeypatch: pytest.MonkeyPatch, failure_mode: str,
) -> None:
    land = failure_mode != "unique-unmerged-pushed-branch"
    config, wid, wt, remote, path, record, pushed_sha = _create_pushed_only_attempt(
        pr_repo, monkeypatch, land_independently=land,
    )
    assert record.pr is not None
    pr_branch = record.pr.branch
    default_branch = config.default_repo.default_branch

    if failure_mode == "provider-unavailable":
        monkeypatch.setattr(providers, "get_provider", lambda *a: SimpleNamespace(
            authority_endpoint=lambda *a: "github.com",
            find_pull_by_head=lambda *a, **k: (_ for _ in ()).throw(providers.ProviderError("offline")),
            confirm_no_pull_by_head_v1=lambda *a, **k: False,
        ))
    elif failure_mode == "provider-open-pr":
        monkeypatch.setattr(providers, "get_provider", lambda *a: SimpleNamespace(
            authority_endpoint=lambda *a: "github.com",
            find_pull_by_head=lambda *a, **k: SimpleNamespace(number=99, state="open"),
            confirm_no_pull_by_head_v1=lambda *a, **k: False,
        ))
    elif failure_mode == "identity-changed":
        record.pr.creation = {**record.pr.creation, "owner": "0" * 64}
        record.pr.creation["binding"] = state._binding(record.pr)
        record.pr.creation["push_binding"] = state._publication_binding(record.pr)
        tracking.save_record(record)
    elif failure_mode == "remote-tip-moved":
        other_sha = git_ops.git("rev-parse", f"origin/{default_branch}", cwd=str(wt)).stdout.strip()
        git_ops.git("--git-dir", str(remote), "update-ref", f"refs/heads/{pr_branch}", other_sha)
    elif failure_mode == "remote-branch-missing":
        git_ops.git("--git-dir", str(remote), "update-ref", "-d", f"refs/heads/{pr_branch}")
    elif failure_mode == "unique-unmerged-checkout":
        (wt / "extra_unmerged.txt").write_text("unique work\n", encoding="utf-8")
        git_ops.git("add", "extra_unmerged.txt", cwd=str(wt))
        git_ops.git("commit", "-m", "unique unmerged checkout commit", cwd=str(wt))
    elif failure_mode == "unique-unmerged-pushed-branch":
        # Even if the retained checkout is reset to upstream, the pushed commit has NOT landed.
        git_ops.git("reset", "--hard", f"origin/{default_branch}", cwd=str(wt))

    before_bytes = path.read_bytes()
    preview = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Should refuse",
        confirm=False,
        dry_run=True,
    )
    assert preview["success"] is False, (failure_mode, preview)
    confirmed = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Should refuse",
        confirm=True,
    )
    assert confirmed["success"] is False, (failure_mode, confirmed)
    assert path.read_bytes() == before_bytes
    assert pushed_sha  # keep lint clean on unpacked value


@pytest.mark.parametrize("record_state", ["closed", "cancelled"])
def test_absent_head_closed_or_cancelled_publishing_preview_reconcile_and_finalize(
    pr_repo: tuple[cfg.Config, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    git_only_mux: None,
    record_state: str,
) -> None:
    config, wid, wt, remote, path, record, pushed_sha = _create_pushed_only_attempt(pr_repo, monkeypatch)
    assert record.pr is not None
    pr_branch = record.pr.branch

    # Simulate a closed/cancelled unnumbered phase=publishing record whose remote PR head is absent.
    git_ops.git("--git-dir", str(remote), "update-ref", "-d", f"refs/heads/{pr_branch}")
    record.pr.state = record_state
    record.pr.closed_at = "2026-12-20T00:00:00"
    tracking.save_record(record)
    record = tracking.load_record(path)
    assert record.pr is not None

    before_bytes = path.read_bytes()
    # Without caller opt-in (e.g., an older frontend), absent-head MUST refuse before mutation.
    unnegotiated = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Should require --allow-absent-head",
        confirm=True,
    )
    assert unnegotiated["success"] is False
    assert "--allow-absent-head" in unnegotiated["error"]
    assert path.read_bytes() == before_bytes

    preview = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Closed unnumbered publishing attempt with absent remote head; work landed",
        confirm=False,
        dry_run=True,
        allow_absent_head=True,
    )
    assert preview["success"] is True, preview
    assert preview["dry_run"] is True
    assert preview["would_reconcile"] is True
    assert preview["publication_outcome"] == "absent-head"
    assert preview["remote_branch_absent"] is True
    assert path.read_bytes() == before_bytes

    confirmed = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Closed unnumbered publishing attempt with absent remote head; work landed",
        confirm=True,
        allow_absent_head=True,
    )
    assert confirmed["success"] is True, confirmed
    assert confirmed["creation_reconciled"] is True
    assert confirmed["publication_outcome"] == "absent-head"
    assert confirmed["remote_branch_absent"] is True
    assert confirmed["state"] == "abandoned"

    # Idempotent replay preserves exact bytes.
    saved = path.read_bytes()
    again = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Closed unnumbered publishing attempt with absent remote head; work landed",
        confirm=True,
        allow_absent_head=True,
    )
    assert again["success"] is True and again["already_reconciled"] is True
    assert again["publication_outcome"] == "absent-head"
    assert path.read_bytes() == saved

    # Retained finalization now succeeds cleanly.
    fresh = tracking.load_record(path)
    assert reconcile.retired(fresh.prs[0])
    assert fresh.prs[0].creation["recovery_outcome"] == "absent-head"
    assert fresh.prs[0].state == "abandoned"
    assert finalize_open_pr_gate.assert_no_live_pr(fresh, config, wid)
    assert finalize.validate_and_finalize(wid, config, retain_checkout=True) is True
    assert tracking.load_record(path).status == "finalized"
    assert pushed_sha


def test_absent_head_cli_parser_handler_and_pr_status_capability_negotiation(
    pr_repo: tuple[cfg.Config, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees.pr_state_cli import cmd_pr_reconcile_creation

    config, wid, _wt, remote, path, record, _pushed_sha = _create_pushed_only_attempt(pr_repo, monkeypatch)
    assert record.pr is not None
    pr_branch = record.pr.branch
    git_ops.git("--git-dir", str(remote), "update-ref", "-d", f"refs/heads/{pr_branch}")
    record.pr.state = "closed"
    record.pr.closed_at = "2026-12-20T00:00:00"
    tracking.save_record(record)
    record = tracking.load_record(path)
    assert record.pr is not None

    # pr-status advertises absent-head in creation_reconciliation_outcomes
    status_payload = pr_ops.pr_status(wid, config=config, live=False)
    assert status_payload["creation_reconciliation_contract"] == reconcile.CONTRACT
    assert "absent-head" in status_payload["creation_reconciliation_outcomes"]

    before_bytes = path.read_bytes()
    capfd.readouterr()
    # CLI parser + handler WITHOUT --allow-absent-head refuses before mutating ledger (old-frontend path)
    args_no_opt = cli.build_parser().parse_args([
        "pr-reconcile-creation", wid,
        "--creation", record.pr.pr_id,
        "--expected-revision", str(record.pr.pr_revision),
        "--reason", "CLI unnegotiated check",
        "--confirm", "--json",
    ])
    assert cmd_pr_reconcile_creation(args_no_opt) == 1
    out_no_opt = json.loads(capfd.readouterr().out)
    assert out_no_opt["success"] is False
    assert "--allow-absent-head" in out_no_opt["error"]
    assert path.read_bytes() == before_bytes

    # CLI parser + handler WITH --allow-absent-head succeeds cleanly (negotiated path)
    args_opt = cli.build_parser().parse_args([
        "pr-reconcile-creation", wid,
        "--creation", record.pr.pr_id,
        "--expected-revision", str(record.pr.pr_revision),
        "--reason", "CLI negotiated check",
        "--confirm", "--allow-absent-head", "--json",
    ])
    assert cmd_pr_reconcile_creation(args_opt) == 0
    out_opt = json.loads(capfd.readouterr().out)
    assert out_opt["success"] is True
    assert out_opt["publication_outcome"] == "absent-head"
    assert out_opt["remote_branch_absent"] is True
    assert out_opt["state"] == "abandoned"

    # Prior-reader rollback regression check: simulate a pre-change backend whose retired()
    # only recognized unknown/pushed-only receipts; replaying confirmation against the
    # persisted absent-head receipt refuses conservatively rather than losing or misclassifying proof.
    persisted = tracking.load_record(path).prs[0]
    assert persisted.state == "abandoned"
    assert persisted.creation["recovery_outcome"] == "absent-head"
    assert reconcile.retired(persisted) is True
    real_retired = reconcile.retired
    monkeypatch.setattr(
        reconcile,
        "retired",
        lambda pr_item: real_retired(pr_item) and pr_item.creation.get("recovery_outcome") in ("unknown", "pushed-only"),
    )
    rollback_replay = reconcile.reconcile_creation(
        wid, config,
        creation_id=persisted.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="CLI negotiated check",
        confirm=True,
        allow_absent_head=True,
    )
    assert rollback_replay["success"] is False
    assert tracking.load_record(path).prs[0].creation["recovery_outcome"] == "absent-head"


def test_absent_head_preserves_retired_receipt_during_numberless_healing_and_distinct_push_head_finalize(
    pr_repo: tuple[cfg.Config, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    git_only_mux: None,
) -> None:
    from agent_worktrees import pr_reconcile

    config, wid, wt, remote, path, record, prepared_sha = _create_pushed_only_attempt(
        pr_repo, monkeypatch, land_independently=True,
    )
    assert record.pr is not None
    pr_branch = record.pr.branch
    default_branch = config.default_repo.default_branch
    upstream = f"refs/remotes/origin/{default_branch}"

    # Create a distinct rewritten head_sha whose tree ALSO landed independently on upstream,
    # while leaving the local branch pr_branch at the original prepared_sha (push_head),
    # which is NOT an ancestor of rewritten_sha or upstream.
    base_sha = git_ops.git("rev-parse", f"origin/{default_branch}", cwd=str(wt)).stdout.strip()
    rewritten_sha = git_ops.git(
        "-c", "user.name=Author", "-c", "user.email=author@example.test",
        "commit-tree", "--no-gpg-sign", f"{prepared_sha}^{{tree}}", "-p", base_sha,
        "-m", "Rewritten attempt head", cwd=str(wt),
    ).stdout.strip()
    git_ops.git("branch", "-f", pr_branch, prepared_sha, cwd=str(wt))
    git_ops.git("--git-dir", str(remote), "update-ref", "-d", f"refs/heads/{pr_branch}")

    # Add a known terminal sibling PR #5055 sharing the same branch, then close the unnumbered attempt
    # with distinct head_sha != creation['push_head'] while local branch remains at prepared_sha.
    sibling_pr = tracking.PRRecord(
        pr_id="sibling-merged-5055",
        number=5055,
        url="https://github.com/example/repo/pull/5055",
        branch=pr_branch,
        state="merged",
        provider="github",
        repo="example/repo",
        opened_at="2026-12-19T00:00:00",
        closed_at="2026-12-19T01:00:00",
        provider_confirmed_terminal=True,
    )
    record.prs.insert(0, sibling_pr)
    attempt = record.prs[1]
    attempt.state = "closed"
    attempt.closed_at = "2026-12-20T00:00:00"
    attempt.head_sha = rewritten_sha
    tracking.save_record(record)
    record = tracking.load_record(path)
    attempt = record.prs[1]

    merged_provider = SimpleNamespace(
        authority_endpoint=lambda *a: "github.com",
        find_pull_by_head=lambda *a, **k: SimpleNamespace(
            number=5055,
            url="https://github.com/example/repo/pull/5055",
            state="closed",
            merged=True,
        ),
        confirm_no_pull_by_head_v1=lambda *a, **k: True,
        get_pull=lambda *a, **k: SimpleNamespace(
            number=5055,
            url="https://github.com/example/repo/pull/5055",
            state="closed",
            merged=True,
            draft=False,
            head_sha=rewritten_sha,
        ),
    )
    monkeypatch.setattr(providers, "get_provider", lambda *a: merged_provider)

    # Confirm retirement succeeds with local branch at prepared_sha (push_head) != rewritten_sha (head_sha)
    confirmed = reconcile.reconcile_creation(
        wid, config,
        creation_id=attempt.pr_id,
        expected_revision=attempt.pr_revision,
        reason="Distinct rewritten head and prepared head both landed",
        confirm=True,
        allow_absent_head=True,
    )
    assert confirmed["success"] is True, confirmed
    assert confirmed["publication_outcome"] == "absent-head"

    # Both commits landed and are excluded from extra unmerged history even though local branch is at push_head
    fresh = tracking.load_record(path)
    retired_attempt = fresh.prs[1]
    assert reconcile.retired(retired_attempt) is True
    assert reconcile.retired_pushed_only_landed(retired_attempt, upstream, str(wt)) is True

    # Numberless active PR healing MUST NOT copy sibling #5055 onto the retired absent-head receipt
    assert pr_reconcile.heal_numberless_active_pr(fresh, config) is False
    after_heal = tracking.load_record(path)
    assert after_heal.prs[1].number is None
    assert after_heal.prs[1].url == ""
    assert after_heal.prs[1].state == "abandoned"
    assert reconcile.retired(after_heal.prs[1]) is True

    # Idempotent replay still succeeds after healing attempt
    replay = reconcile.reconcile_creation(
        wid, config,
        creation_id=attempt.pr_id,
        expected_revision=attempt.pr_revision,
        reason="Distinct rewritten head and prepared head both landed",
        confirm=True,
        allow_absent_head=True,
    )
    assert replay["success"] is True and replay["already_reconciled"] is True

    # Retained finalization succeeds and leaves the retired receipt intact
    assert finalize.validate_and_finalize(wid, config, retain_checkout=True) is True
    finalized = tracking.load_record(path)
    assert finalized.status == "finalized"
    assert finalized.prs[1].number is None
    assert finalized.prs[1].state == "abandoned"
    assert reconcile.retired(finalized.prs[1]) is True


@pytest.mark.parametrize("failure_mode", [
    "remote-head-still-present",
    "remote-tip-unknown",
    "missing-push-head-object",
    "unlanded-push-head",
    "provider-open-pr",
    "local-branch-moved",
])
def test_absent_head_refuses_unsafe_or_unverified_cases(
    pr_repo: tuple[cfg.Config, str, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    land = failure_mode != "unlanded-push-head"
    config, wid, wt, remote, path, record, pushed_sha = _create_pushed_only_attempt(
        pr_repo, monkeypatch, land_independently=land,
    )
    assert record.pr is not None
    pr_branch = record.pr.branch
    default_branch = config.default_repo.default_branch

    if failure_mode != "remote-head-still-present":
        git_ops.git("--git-dir", str(remote), "update-ref", "-d", f"refs/heads/{pr_branch}")

    record.pr.state = "closed"
    record.pr.closed_at = "2026-12-20T00:00:00"
    if failure_mode == "missing-push-head-object":
        fake_sha = "f" * 40
        record.pr.head_sha = fake_sha
        record.pr.creation = {**record.pr.creation, "push_head": fake_sha}
        record.pr.creation["push_binding"] = state._publication_binding(record.pr)
    tracking.save_record(record)
    record = tracking.load_record(path)
    assert record.pr is not None

    if failure_mode == "remote-tip-unknown":
        real_tip = pr_publish._tip

        def tip_for_branch(remote_name: str, branch: str, cwd: str) -> str | None:
            if branch == pr_branch:
                return None
            return real_tip(remote_name, branch, cwd)

        monkeypatch.setattr(pr_publish, "_tip", tip_for_branch)
    elif failure_mode == "unlanded-push-head":
        git_ops.git("reset", "--hard", f"origin/{default_branch}", cwd=str(wt))
    elif failure_mode == "provider-open-pr":
        monkeypatch.setattr(providers, "get_provider", lambda *a: SimpleNamespace(
            authority_endpoint=lambda *a: "github.com",
            find_pull_by_head=lambda *a, **k: SimpleNamespace(number=101, state="open"),
            confirm_no_pull_by_head_v1=lambda *a, **k: False,
        ))
    elif failure_mode == "local-branch-moved":
        other_sha = git_ops.git("rev-parse", f"origin/{default_branch}", cwd=str(wt)).stdout.strip()
        git_ops.git("branch", "-f", pr_branch, other_sha, cwd=str(wt))

    before = path.read_bytes()
    preview = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Should refuse",
        confirm=False,
        dry_run=True,
        allow_absent_head=True,
    )
    assert preview["success"] is False, (failure_mode, preview)
    if failure_mode == "remote-tip-unknown":
        assert "Cannot confirm remote PR head" in preview["error"]
    confirmed = reconcile.reconcile_creation(
        wid, config,
        creation_id=record.pr.pr_id,
        expected_revision=record.pr.pr_revision,
        reason="Should refuse",
        confirm=True,
        allow_absent_head=True,
    )
    assert confirmed["success"] is False, (failure_mode, confirmed)
    assert path.read_bytes() == before
    assert pushed_sha


def test_confirm_only_known_terminal_page_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_worktrees.providers import github_head_absence
    from agent_worktrees.providers.github import GitHubProvider

    seen_argvs: list[list[str]] = []
    payload: list[dict[str, Any]] = []

    def fake_run_cli(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_argvs.append(args)
        return subprocess.CompletedProcess(args, 0, json.dumps(payload), "")

    monkeypatch.setattr(github_head_absence, "run_cli", fake_run_cli)
    provider = GitHubProvider()
    branch = "pr/reused-head"

    def make_rows(count: int) -> tuple[list[dict[str, Any]], dict[int, str]]:
        rows = [
            {
                "number": idx,
                "state": "closed",
                "merged_at": "2026-11-04T07:17:00Z",
                "base": {"repo": {"full_name": "example/repo"}},
                "head": {"ref": branch},
            }
            for idx in range(1, count + 1)
        ]
        return rows, {idx: "merged" for idx in range(1, count + 1)}

    rows_99, known_99 = make_rows(99)
    payload[:] = rows_99
    assert github_head_absence.confirm_only_known_terminal(
        provider, "example/repo", branch, known_terminal=known_99,
    ) is True
    assert "per_page=100" in seen_argvs[-1]

    rows_100, known_100 = make_rows(100)
    payload[:] = rows_100
    assert github_head_absence.confirm_only_known_terminal(
        provider, "example/repo", branch, known_terminal=known_100,
    ) is False
    assert "per_page=100" in seen_argvs[-1]
