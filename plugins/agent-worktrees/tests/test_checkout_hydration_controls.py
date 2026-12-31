"""Tests for persisted holds, auto/manual policy CLI and hydration list projection (Phase 5)."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agent_worktrees import __main__ as cli_main
from agent_worktrees import checkout_hydration as hydration
from agent_worktrees import checkout_hydration_auto as auto
from agent_worktrees import checkout_hydration_catalog as catalog
from agent_worktrees import checkout_hydration_cli as hydration_cli
from agent_worktrees import checkout_hydration_controls as controls
from agent_worktrees import config as cfg
from agent_worktrees import execution_spaces, procs, sessions, tracking

WT_ID = "fixture-win-20261224-100000-abcd"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    base = tmp_path.resolve()
    monkeypatch.setattr(cfg, "_home", lambda: base / "home")
    records = base / "proj" / "worktrees"
    records.mkdir(parents=True)
    monkeypatch.setattr(cfg, "tracking_dir", lambda _repo=None: records)
    monkeypatch.setattr(cfg, "project_dir", lambda _project=None: records.parent)
    monkeypatch.setattr(
        sessions, "verify_worktree_active",
        lambda *_a, **_k: SimpleNamespace(probes_ok=True, active=False),
    )
    monkeypatch.setattr(procs, "checkout_retirement_blocker", lambda *_a, **_k: None)
    monkeypatch.setattr(execution_spaces, "require_record_mutation", lambda *_a, **_k: None)
    anchor = base / "anchor"
    anchor.mkdir()
    _git(anchor, "init", "-q", "-b", "main")
    _git(anchor, "config", "user.email", "t@example.invalid")
    _git(anchor, "config", "user.name", "t")
    (anchor / "a.txt").write_text("a\n", encoding="utf-8")
    _git(anchor, "add", ".")
    _git(anchor, "commit", "-q", "-m", "init")
    root = base / "worktrees"
    root.mkdir()
    checkout = root / WT_ID
    branch = f"worktree/{WT_ID}"
    _git(anchor, "worktree", "add", "-q", "-b", branch, str(checkout))
    _git(checkout, "config", "user.email", "t@example.invalid")
    _git(checkout, "config", "user.name", "t")
    (checkout / "wip.txt").write_text("wip\n", encoding="utf-8")
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-q", "-m", "wip")
    ledger = records / f"{WT_ID}.yaml"
    record = tracking.WorktreeRecord(
        worktree_id=WT_ID, branch=branch, worktree_path=str(checkout), repo="sample",
        machine="fixture", platform="windows", started_at="2026-12-24T10:00:00Z",
        last_resumed_at="2026-12-24T10:00:00Z", resume_count=0, title="t", status="active",
        completed_at=None,
    )
    tracking.save_record(record, ledger)
    config = SimpleNamespace(
        repo_name="sample",
        default_repo=SimpleNamespace(
            anchor=str(anchor), worktree_root=str(root), remote="origin", default_branch="main",
        ),
    )
    return SimpleNamespace(
        anchor=anchor, root=root, checkout=checkout, branch=branch, ledger=ledger,
        config=config, entry=catalog.entry_path(root, WT_ID),
        project_dir=records.parent,
    )


def test_persisted_hold_blocks_plan_manual_and_automatic_dehydrate(env: SimpleNamespace) -> None:
    record = tracking.load_record(env.ledger)
    controls.set_policy_mode(auto.MODE_AUTOMATIC, env.config)
    assert auto.note_exit(record, env.config) is True
    assert (auto._state_dir(env.ledger) / auto.CANDIDATE).exists()

    held = controls.set_hold(WT_ID, "  keeping local cache warm  ", env.config)
    assert held["held"] is True
    assert held["hold"]["reason"] == "keeping local cache warm"
    assert held["hold"]["set_at"]
    # Setting a hold withdraws any already-queued automatic candidate.
    assert not (auto._state_dir(env.ledger) / auto.CANDIDATE).exists()

    with pytest.raises(hydration.HydrationRefused) as plan_exc:
        hydration.plan(WT_ID, env.config)
    assert plan_exc.value.code == "dehydration-hold"
    assert plan_exc.value.details["hold"]["reason"] == "keeping local cache warm"

    # Manual dehydrate never silently overrides an active hold.
    with pytest.raises(hydration.HydrationRefused) as manual_exc:
        hydration.dehydrate(WT_ID, env.config)
    assert manual_exc.value.code == "dehydration-hold"
    assert env.checkout.exists() and not env.entry.exists()

    # Automatic pass drops a queued candidate when held.
    assert auto.note_exit(record, env.config) is True
    pass_result = auto.run_pending(env.config)
    assert pass_result["candidates"] == [
        {"worktree_id": WT_ID, "outcome": "dropped", "reason": "dehydration-hold"},
    ]
    assert env.checkout.exists()

    cleared = controls.clear_hold(WT_ID, env.config)
    assert cleared["held"] is False and cleared["cleared"] is True
    assert controls.clear_hold(WT_ID, env.config)["cleared"] is False

    result = hydration.dehydrate(WT_ID, env.config)
    assert result["state"] == "dehydrated" and not env.checkout.exists()


def test_hold_persists_across_rehydrate_and_malformed_hold_fails_closed(env: SimpleNamespace) -> None:
    hydration.dehydrate(WT_ID, env.config)
    # A hold set while dehydrated survives rehydration and blocks later dehydration.
    controls.set_hold(WT_ID, "active debugging after resume", env.config)
    hydration.rehydrate(WT_ID, env.config)
    assert env.checkout.exists()

    with pytest.raises(hydration.HydrationRefused) as exc:
        hydration.dehydrate(WT_ID, env.config)
    assert exc.value.code == "dehydration-hold"

    # A corrupt hold file fails closed instead of silently allowing dehydration.
    controls.hold_path(env.ledger).write_text("{corrupt", encoding="utf-8")
    with pytest.raises(hydration.HydrationRefused) as corrupt_exc:
        hydration.dehydrate(WT_ID, env.config)
    assert corrupt_exc.value.code == "hold-unreadable"

    with pytest.raises(hydration.HydrationRefused) as bad_reason:
        controls.set_hold(WT_ID, "   ", env.config)
    assert bad_reason.value.code == "invalid-reason"


def test_policy_status_and_set_mode_preserve_other_config_keys(env: SimpleNamespace) -> None:
    initial = controls.policy_status(env.config)
    assert initial["mode"] == "manual" and initial["configured"] is False

    config_file = env.project_dir / "config.yaml"
    config_file.write_text(
        yaml.safe_dump({"machine": "fixture", "checkout_dehydration": {"note": "keep"}}, sort_keys=False),
        encoding="utf-8",
    )
    updated = controls.set_policy_mode("automatic", env.config)
    assert updated["mode"] == "automatic" and updated["configured"] is True
    assert auto.policy_mode("sample") == "automatic"
    saved = yaml.safe_load(config_file.read_text(encoding="utf-8"))
    assert saved["machine"] == "fixture"
    assert saved["checkout_dehydration"] == {"note": "keep", "mode": "automatic"}

    back = controls.set_policy_mode("manual", env.config)
    assert back["mode"] == "manual"
    assert auto.policy_mode("sample") == "manual"

    with pytest.raises(hydration.HydrationRefused) as bad_mode:
        controls.set_policy_mode("always", env.config)
    assert bad_mode.value.code == "invalid-mode"

    config_file.write_text("- not-a-mapping\n", encoding="utf-8")
    assert controls.policy_status(env.config)["malformed"] is True
    with pytest.raises(hydration.HydrationRefused) as malformed:
        controls.set_policy_mode("automatic", env.config)
    assert malformed.value.code == "config-unreadable"


def test_prior_state_and_list_projection_preserve_base_state_stages_and_holds(env: SimpleNamespace) -> None:
    record = tracking.load_record(env.ledger)
    # Ordinary hydrated unheld worktree omits hydration projection.
    assert controls.project_hydration(record, turn_count=0) is None
    assert "hydration" not in cli_main._worktree_to_dict(record)

    # Hydrated held worktree surfaces the hold without mutating state.
    controls.set_hold(WT_ID, "pinned for repro", env.config)
    held_dict = cli_main._worktree_to_dict(record)
    assert held_dict["hydration"] == {
        "state": "hydrated",
        "hold": {"reason": "pinned for repro", "set_at": held_dict["hydration"]["hold"]["set_at"]},
    }
    controls.clear_hold(WT_ID, env.config)

    # Clean WIP checkout captures git_state='wip' and ahead=1 at dehydration.
    hydration.dehydrate(WT_ID, env.config)
    entry = catalog.read_entry(env.entry)
    assert entry is not None
    assert entry["prior_state"]["git_state"] == "wip"
    assert entry["prior_state"]["ahead"] == 1

    projected = cli_main._worktree_to_dict(record)["hydration"]
    assert projected["state"] == "dehydrated"
    assert projected["stage"] == "dehydrated"
    assert projected["base_state"] == "wip"
    assert projected["ahead"] == 1
    assert not env.checkout.exists()  # passive projection never hydrates

    # Interrupted stage and recovery hold surface explicitly.
    entry["stage"] = catalog.STAGE_REHYDRATING
    catalog.write_entry(env.entry, entry)
    rehydrating_proj = controls.project_hydration(record)
    assert rehydrating_proj is not None and rehydrating_proj["state"] == "rehydrating"

    entry["stage"] = catalog.STAGE_DEHYDRATED
    entry["recovery_hold"] = {"reason": "reconcile claims"}
    catalog.write_entry(env.entry, entry)
    rec_proj = controls.project_hydration(record)
    assert rec_proj is not None and rec_proj["state"] == "hold"
    assert rec_proj["recovery_hold"] == {"reason": "reconcile claims"}

    # Finalized status does not mask a recorded WIP prior_state (stamp-reopened case);
    # a legacy entry without prior_state.git_state falls back to 'completed'.
    record.status = "finalized"
    reopened_proj = controls.project_hydration(record)
    assert reopened_proj is not None and reopened_proj["base_state"] == "wip"
    entry["prior_state"].pop("git_state", None)
    catalog.write_entry(env.entry, entry)
    finalized_proj = controls.project_hydration(record)
    assert finalized_proj is not None and finalized_proj["base_state"] == "completed"


def test_clean_unused_convo_prior_state_and_cli_round_trip(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # Create a clean branch directly from main with no commits on it (unused / CONVO candidate).
    unused_id = "fixture-win-20261224-100001-0001"
    unused_checkout = env.root / unused_id
    unused_branch = f"worktree/{unused_id}"
    _git(env.anchor, "worktree", "add", "-q", "-b", unused_branch, str(unused_checkout))
    unused_ledger = env.project_dir / "worktrees" / f"{unused_id}.yaml"
    tracking.save_record(
        tracking.WorktreeRecord(
            worktree_id=unused_id, branch=unused_branch, worktree_path=str(unused_checkout), repo="sample",
            machine="fixture", platform="windows", started_at="2026-12-24T10:00:00Z",
            last_resumed_at="2026-12-24T10:00:00Z", resume_count=0, title="unused", status="active",
            completed_at=None,
        ),
        unused_ledger,
    )
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    hydration_cli.add_parsers(sub)

    assert hydration_cli.cmd_hydration(parser.parse_args(["dehydrate", "--capabilities"])) == 0
    caps = json.loads(capsys.readouterr().out)
    assert caps["holds"] is True
    assert caps["policy_control"] is True
    assert caps["list_projection"] is True
    for op in ("hold", "clear-hold", "policy", "set-mode"):
        assert op in caps["operations"]

    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--hold", unused_id, "--reason", "manual hold", "--json"])
    ) == 0
    assert json.loads(capsys.readouterr().out)["held"] is True

    assert hydration_cli.cmd_hydration(parser.parse_args(["dehydrate", unused_id, "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "dehydration-hold"

    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--clear-hold", unused_id, "--json"])
    ) == 0
    assert json.loads(capsys.readouterr().out)["held"] is False

    assert hydration_cli.cmd_hydration(parser.parse_args(["dehydrate", unused_id, "--json"])) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "dehydrated"

    record = tracking.load_record(unused_ledger)
    proj = controls.project_hydration(record, turn_count=3)
    assert proj is not None and proj["base_state"] == "unused" and proj["ahead"] == 0

    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--set-mode", "automatic", "--json"])
    ) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "automatic"
    assert hydration_cli.cmd_hydration(parser.parse_args(["hydration", "--policy", "--json"])) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "automatic"


def test_dry_run_previews_leave_holds_candidates_config_and_notifications_unchanged(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    notified: list[str | None] = []
    monkeypatch.setattr(controls, "_notify_change", lambda path: notified.append(path))
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)

    config_file = env.project_dir / "config.yaml"
    config_file.write_text(yaml.safe_dump({"checkout_dehydration": {"mode": "automatic"}}), encoding="utf-8")
    record = tracking.load_record(env.ledger)
    assert auto.note_exit(record, env.config) is True
    candidate = auto._state_dir(env.ledger) / auto.CANDIDATE
    assert candidate.exists()

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    hydration_cli.add_parsers(sub)

    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--hold", WT_ID, "--reason", "preview hold", "--dry-run", "--json"])
    ) == 0
    hold_preview = json.loads(capsys.readouterr().out)
    assert hold_preview["dry_run"] is True and hold_preview["would_hold"] is True
    assert not controls.hold_path(env.ledger).exists()
    assert candidate.exists()
    assert notified == []

    controls.set_hold(WT_ID, "real hold", env.config)
    assert notified == [str(env.checkout)]
    notified.clear()

    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--clear-hold", WT_ID, "-n", "--json"])
    ) == 0
    clear_preview = json.loads(capsys.readouterr().out)
    assert clear_preview["dry_run"] is True and clear_preview["would_clear"] is True
    assert controls.hold_path(env.ledger).exists()
    assert notified == []

    controls.clear_hold(WT_ID, env.config)
    assert notified == [str(env.checkout)]

    before_config = config_file.read_text(encoding="utf-8")
    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--set-mode", "manual", "--dry-run", "--json"])
    ) == 0
    mode_preview = json.loads(capsys.readouterr().out)
    assert mode_preview["dry_run"] is True and mode_preview["would_change"] is True
    assert mode_preview["current_mode"] == "automatic" and mode_preview["mode"] == "manual"
    assert config_file.read_text(encoding="utf-8") == before_config


def test_non_string_policy_mode_and_cross_process_lock_contention(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_file = env.project_dir / "config.yaml"
    config_file.write_text("checkout_dehydration:\n  mode: []\n", encoding="utf-8")
    status = controls.policy_status(env.config)
    assert status["mode"] == "manual" and status["configured"] is False and status["malformed"] is True

    with pytest.raises(hydration.HydrationRefused) as bad_type:
        controls.set_policy_mode(["automatic"], env.config)  # type: ignore[arg-type]
    assert bad_type.value.code == "invalid-mode"

    seen_require_sidecar: list[bool] = []

    class _ContendedLock:
        def __init__(self, _path: Path, *, require_sidecar: bool = False) -> None:
            seen_require_sidecar.append(require_sidecar)

        def __enter__(self) -> _ContendedLock:
            raise TimeoutError("sidecar lock busy")

        def __exit__(self, *_a: object) -> None:
            return None

    monkeypatch.setattr(tracking, "_RecordLock", _ContendedLock)
    config_file.write_text("checkout_dehydration:\n  mode: manual\n", encoding="utf-8")
    with pytest.raises(hydration.HydrationRefused) as busy_exc:
        controls.set_policy_mode("automatic", env.config)
    assert busy_exc.value.code == "busy"
    assert seen_require_sidecar == [True]
    assert yaml.safe_load(config_file.read_text(encoding="utf-8"))["checkout_dehydration"]["mode"] == "manual"


def test_merged_squash_merged_and_reopened_finalized_prior_states(env: SimpleNamespace) -> None:
    # 1. Normal merge: wip branch merged into main -> ahead == 0 with reflog commit -> completed.
    _git(env.anchor, "merge", "--ff-only", env.branch)
    hydration.dehydrate(WT_ID, env.config)
    normal_entry = catalog.read_entry(env.entry)
    assert normal_entry is not None
    assert normal_entry["prior_state"]["git_state"] == "completed"
    record = tracking.load_record(env.ledger)
    proj = controls.project_hydration(record)
    assert proj is not None and proj["base_state"] == "completed"

    # 2. Squash merge: ahead == 1 on branch, same content on main -> completed.
    sq_id = "fixture-win-20261224-100002-0002"
    sq_checkout = env.root / sq_id
    sq_branch = f"worktree/{sq_id}"
    _git(env.anchor, "worktree", "add", "-q", "-b", sq_branch, str(sq_checkout))
    _git(sq_checkout, "config", "user.email", "t@example.invalid")
    _git(sq_checkout, "config", "user.name", "t")
    (sq_checkout / "sq.txt").write_text("squashed\n", encoding="utf-8")
    _git(sq_checkout, "add", ".")
    _git(sq_checkout, "commit", "-q", "-m", "squash me")
    _git(env.anchor, "merge", "--squash", sq_branch)
    _git(env.anchor, "commit", "-q", "-m", "squash merged")
    sq_ledger = env.project_dir / "worktrees" / f"{sq_id}.yaml"
    tracking.save_record(
        tracking.WorktreeRecord(
            worktree_id=sq_id, branch=sq_branch, worktree_path=str(sq_checkout), repo="sample",
            machine="fixture", platform="windows", started_at="2026-12-24T10:00:00Z",
            last_resumed_at="2026-12-24T10:00:00Z", resume_count=0, title="sq", status="active",
            completed_at=None,
        ),
        sq_ledger,
    )
    hydration.dehydrate(sq_id, env.config)
    sq_entry = catalog.read_entry(catalog.entry_path(env.root, sq_id))
    assert sq_entry is not None and sq_entry["prior_state"]["git_state"] == "completed"

    # 3. Finalized checkout whose HEAD moved past finalized_checkout stamp -> wip (never masked).
    fin_id = "fixture-win-20261224-100003-0003"
    fin_checkout = env.root / fin_id
    fin_branch = f"worktree/{fin_id}"
    _git(env.anchor, "worktree", "add", "-q", "-b", fin_branch, str(fin_checkout))
    _git(fin_checkout, "config", "user.email", "t@example.invalid")
    _git(fin_checkout, "config", "user.name", "t")
    stamped_head = _git(fin_checkout, "rev-parse", "HEAD")
    (fin_checkout / "reopened.txt").write_text("new work\n", encoding="utf-8")
    _git(fin_checkout, "add", ".")
    _git(fin_checkout, "commit", "-q", "-m", "new work after finalize")
    fin_ledger = env.project_dir / "worktrees" / f"{fin_id}.yaml"
    tracking.save_record(
        tracking.WorktreeRecord(
            worktree_id=fin_id, branch=fin_branch, worktree_path=str(fin_checkout), repo="sample",
            machine="fixture", platform="windows", started_at="2026-12-24T10:00:00Z",
            last_resumed_at="2026-12-24T10:00:00Z", resume_count=0, title="fin", status="finalized",
            completed_at="2026-12-24T10:01:00Z",
            finalized_checkout={"head": stamped_head, "branch": fin_branch},
        ),
        fin_ledger,
    )
    hydration.dehydrate(fin_id, env.config)
    fin_entry = catalog.read_entry(catalog.entry_path(env.root, fin_id))
    assert fin_entry is not None and fin_entry["prior_state"]["git_state"] == "wip"
    fin_proj = controls.project_hydration(tracking.load_record(fin_ledger))
    assert fin_proj is not None and fin_proj["base_state"] == "wip"


def test_passive_projection_does_not_retry_busy_hold_files(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    controls.set_hold(WT_ID, "busy test", env.config)
    record = tracking.load_record(env.ledger)
    shared_calls = 0

    def _fail_if_called(_op: object) -> object:
        nonlocal shared_calls
        shared_calls += 1
        raise AssertionError("passive projection must not invoke sharing retry loop")

    monkeypatch.setattr(auto, "_shared", _fail_if_called)
    real_read_text = Path.read_text

    def _busy_hold_read(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == controls.HOLD_FILE:
            raise PermissionError("sharing violation")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", _busy_hold_read)
    projected = controls.project_hydration(record)
    assert shared_calls == 0
    assert projected is not None and projected["state"] == "hydrated"
    assert "sharing violation" in projected["hold_error"]


@pytest.mark.parametrize("error_kind", ["timeout", "admission"])
def test_cmd_hydration_maps_lock_timeout_and_admission_busy_to_busy_code(
    env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error_kind: str,
) -> None:
    from agent_worktrees.launch_admission import LaunchAdmissionBusy

    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)

    def _raise_busy(*_a: object, **_k: object) -> object:
        if error_kind == "timeout":
            raise TimeoutError("Timed out waiting for finalization lock.")
        raise LaunchAdmissionBusy("launch admission held by another caller")

    monkeypatch.setattr(hydration, "dehydrate", _raise_busy)
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    hydration_cli.add_parsers(sub)
    rc = hydration_cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--json"]))
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["complete"] is False
    assert payload["code"] == "busy"


def test_resident_current_row_projection_round_trips_held_and_dehydrated_rows(
    env: SimpleNamespace, tmp_path: Path,
) -> None:
    from agent_worktrees import worktrees_projection

    store = worktrees_projection.WorktreesProjection(tmp_path / "current.sqlite3")
    try:
        record = tracking.load_record(env.ledger)
        controls.set_hold(WT_ID, "keep checkout warm", env.config)
        held_row = cli_main._worktree_to_dict(record, current_only=True)
        assert held_row["hydration"]["hold"]["reason"] == "keep checkout warm"
        store.publish("sample", [held_row], observed_at=100.0)
        assert store.read("sample")["worktrees"] == [held_row]
        assert worktrees_projection.read_advisory(tmp_path / "current.sqlite3", "sample")["worktrees"] == [held_row]

        controls.clear_hold(WT_ID, env.config)
        hydration.dehydrate(WT_ID, env.config)
        dehydrated_row = cli_main._worktree_to_dict(record, current_only=True)
        assert dehydrated_row["hydration"]["state"] == "dehydrated"
        assert dehydrated_row["hydration"]["base_state"] == "wip"
        store.publish("sample", [dehydrated_row], observed_at=101.0)
        assert store.read("sample")["worktrees"] == [dehydrated_row]
        assert worktrees_projection.read_advisory(
            tmp_path / "current.sqlite3", "sample",
        )["worktrees"] == [dehydrated_row]
    finally:
        store.close()


def test_unsupported_hydration_dry_run_combinations_are_refused(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cfg, "load_config", lambda *_a, **_k: env.config)
    controls.set_policy_mode(auto.MODE_AUTOMATIC, env.config)
    record = tracking.load_record(env.ledger)
    assert auto.note_exit(record, env.config) is True

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    hydration_cli.add_parsers(sub)

    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--run-pending", "--dry-run", "--json"])
    ) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "usage"
    assert env.checkout.exists()

    # Create a dehydrated entry and remove the tracking record so --recover --apply would write it.
    hydration.dehydrate(WT_ID, env.config)
    env.ledger.unlink()
    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--recover", "--apply", "--dry-run", "--json"])
    ) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "usage"
    assert not env.ledger.exists()


def test_switching_to_manual_blocks_waiting_automatic_candidate_inside_removal_guard(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    controls.set_policy_mode(auto.MODE_AUTOMATIC, env.config)
    record = tracking.load_record(env.ledger)
    assert auto.note_exit(record, env.config) is True
    real_dehydrate = hydration.dehydrate

    def _switch_before_lock(worktree_id: str, config: object, **kwargs: object) -> dict[str, object]:
        # Simulate the operator flipping mode to manual after _process_candidate read automatic.
        controls.set_policy_mode(auto.MODE_MANUAL, env.config)
        return real_dehydrate(worktree_id, config, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(hydration, "dehydrate", _switch_before_lock)
    result = auto.run_pending(env.config)
    assert result["candidates"] == [{"worktree_id": WT_ID, "outcome": "dropped", "reason": "policy-manual"}]
    assert env.checkout.exists() and not env.entry.exists()


def test_snapshot_prior_state_honors_cherry_timeout_cap(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import Any

    from agent_worktrees import git_ops

    seen_timeouts: list[tuple[tuple[str, ...], float]] = []
    real_git: Any = git_ops.git

    def _recording_git(*args: str, **kwargs: Any) -> Any:
        if "cherry" in args:
            seen_timeouts.append((args, float(kwargs.get("timeout", 0))))
        return real_git(*args, **kwargs)

    monkeypatch.setattr(git_ops, "_CHERRY_MAX_BEHIND", 0)
    monkeypatch.setattr(git_ops, "_FAR_BEHIND_CHERRY_TIMEOUT", 1.5)
    monkeypatch.setattr(git_ops, "git", _recording_git)
    # Add a commit on main so behind == 1 > _CHERRY_MAX_BEHIND (0).
    (env.anchor / "main_advance.txt").write_text("ahead on main\n", encoding="utf-8")
    _git(env.anchor, "add", ".")
    _git(env.anchor, "commit", "-q", "-m", "advance main")

    record = tracking.load_record(env.ledger)
    prior = controls.snapshot_prior_state(record, env.anchor, env.branch, env.config)
    assert prior["git_state"] == "wip"
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0][1] == 1.5
