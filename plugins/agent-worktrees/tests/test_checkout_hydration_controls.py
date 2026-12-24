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

    # Finalized dehydrated worktree projects base_state='completed'.
    record.status = "finalized"
    finalized_proj = controls.project_hydration(record)
    assert finalized_proj is not None and finalized_proj["base_state"] == "completed"


def test_clean_unused_convo_prior_state_and_cli_round_trip(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    # Reset branch back to main so ahead == 0 (unused / CONVO candidate).
    _git(env.checkout, "reset", "--hard", "main")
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
        parser.parse_args(["hydration", "--hold", WT_ID, "--reason", "manual hold", "--json"])
    ) == 0
    assert json.loads(capsys.readouterr().out)["held"] is True

    assert hydration_cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--json"])) == 1
    assert json.loads(capsys.readouterr().out)["code"] == "dehydration-hold"

    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--clear-hold", WT_ID, "--json"])
    ) == 0
    assert json.loads(capsys.readouterr().out)["held"] is False

    assert hydration_cli.cmd_hydration(parser.parse_args(["dehydrate", WT_ID, "--json"])) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "dehydrated"

    record = tracking.load_record(env.ledger)
    proj = controls.project_hydration(record, turn_count=3)
    assert proj is not None and proj["base_state"] == "unused" and proj["ahead"] == 0

    assert hydration_cli.cmd_hydration(
        parser.parse_args(["hydration", "--set-mode", "automatic", "--json"])
    ) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "automatic"
    assert hydration_cli.cmd_hydration(parser.parse_args(["hydration", "--policy", "--json"])) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "automatic"
