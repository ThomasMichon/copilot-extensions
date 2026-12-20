"""Regression tests for stale handoff_id handling in creation_text and launch-seed-clear."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import __main__ as main_mod
from agent_worktrees import config as cfg
from agent_worktrees import (
    embody_completion, launch_seed_clear, launch_seed_state as state, output, tracking,
)


def _make_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wt_id: str = "wt-a") -> Path:
    wt_root = tmp_path / "worktrees"
    checkout = wt_root / wt_id
    checkout.mkdir(parents=True, exist_ok=True)
    project_dir = cfg.project_dir("demo")
    project_dir.mkdir(parents=True, exist_ok=True)
    tracking_dir = project_dir / "worktrees"
    (project_dir / "config.yaml").write_text(
        json.dumps({
            "repo_name": "demo", "machine": "test",
            "repos": {
                "demo": {
                    "anchor": str(tmp_path / "anchor"),
                    "worktree_root": str(wt_root),
                    "default_branch": "dev",
                },
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg, "tracking_dir", lambda *a, **k: tracking_dir)
    monkeypatch.setattr(cfg, "project_name", lambda *a, **k: "demo")
    monkeypatch.setattr(
        state.status_monitor_runtime, "_status_monitor_enabled", lambda: False,
    )
    return tracking.create_new_record(
        wt_id, f"worktree/{wt_id}", str(checkout), "demo", "test", "windows", tracking_dir,
    ).yaml_path


def test_creation_text_skips_unconfirmed_handoff_id_so_unseeded_embody_does_not_deadlock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _make_record(tmp_path, monkeypatch)
    staged = state.stage(path, kind="new", text="stale creation prompt")
    assert staged is not None
    record = tracking.load_record(path)
    assert state.creation_text(path, record) == "stale creation prompt"

    receipt = state.take(path, seed_id=staged.seed_id, kind="new")
    assert receipt["seed"]["handoff_id"]
    record = tracking.load_record(path)
    # Unconfirmed handoff_id must not be resurrected for unseeded cold launches.
    assert state.creation_text(path, record) is None
    # Explicit new --seed still refuses until the operator explicitly clears it,
    # and directs the operator to launch-seed-clear.
    with pytest.raises(ValueError, match="launch-seed-clear"):
        embody_completion.prepare_startup_seed(
            ["copilot"], path, "new explicit prompt", explicit=True,
        )


def test_launch_seed_clear_removes_confirmed_stale_handoff_and_preserves_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _make_record(tmp_path, monkeypatch, wt_id="wt-stale")
    staged = state.stage(path, kind="new", text="old prompt")
    assert staged is not None
    receipt = state.take(path, seed_id=staged.seed_id, kind="new")
    handoff_id = str(receipt["seed"]["handoff_id"])

    # Mismatched --handoff-id refuses and leaves state untouched.
    with output.capture_json_output() as buf:
        rc = launch_seed_clear.clear_launch_seed(argparse.Namespace(
            worktree_id="wt-stale", handoff_id="wrong-id", include_unclaimed=False, json=True,
        ))
    assert rc == 3
    err_payload: dict[str, Any] = json.loads(buf.getvalue())
    assert "does not match" in err_payload["error"]
    assert state.peek(path) is not None

    # Exact --handoff-id succeeds, clears launch-seed.json, and preserves the worktree record.
    with output.capture_json_output() as buf:
        rc = launch_seed_clear.clear_launch_seed(argparse.Namespace(
            worktree_id="wt-stale", handoff_id=handoff_id, include_unclaimed=False, json=True,
        ))
    assert rc == 0
    ok_payload: dict[str, Any] = json.loads(buf.getvalue())
    assert ok_payload == {
        "version": 1,
        "ok": True,
        "worktree_id": "wt-stale",
        "cleared": True,
        "seed_id": staged.seed_id,
        "kind": "new",
        "handoff_id": handoff_id,
    }
    assert path.is_file()
    assert state.peek(path) is None

    # Subsequent explicit --seed launch preparation succeeds cleanly.
    cmd, new_seed_id = embody_completion.prepare_startup_seed(
        ["copilot"], path, "fresh prompt after clear", explicit=True,
    )
    assert new_seed_id is not None and new_seed_id != staged.seed_id
    assert cmd[-2:] == ["--", "copilot"]

    # Repeated clear when nothing is pending is idempotent (without --handoff-id).
    state.remove(path, remove_record=False)
    with output.capture_json_output() as buf:
        rc = launch_seed_clear.clear_launch_seed(argparse.Namespace(
            worktree_id="wt-stale", handoff_id=None, include_unclaimed=False, json=True,
        ))
    assert rc == 0
    noop_payload: dict[str, Any] = json.loads(buf.getvalue())
    assert noop_payload == {
        "version": 1,
        "ok": True,
        "worktree_id": "wt-stale",
        "cleared": False,
        "reason": "no-pending-seed",
    }


def test_launch_seed_clear_guards_unclaimed_seed_unless_opted_in_and_cli_parses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _make_record(tmp_path, monkeypatch, wt_id="wt-unclaimed")
    state.stage(path, kind="new", text="fresh unclaimed seed")

    # Without --include-unclaimed, an unclaimed seed is protected.
    with output.capture_json_output() as buf:
        rc = launch_seed_clear.clear_launch_seed(argparse.Namespace(
            worktree_id="wt-unclaimed", handoff_id=None, include_unclaimed=False, json=True,
        ))
    assert rc == 3
    payload: dict[str, Any] = json.loads(buf.getvalue())
    assert "include-unclaimed" in payload["error"]
    assert state.peek(path) is not None

    # With --include-unclaimed, it clears cleanly via CLI parser dispatch.
    parser = main_mod.build_parser()
    parsed = parser.parse_args([
        "launch-seed-clear", "--worktree-id", "wt-unclaimed", "--include-unclaimed", "--json",
    ])
    assert parsed.command == "launch-seed-clear"
    with output.capture_json_output() as buf:
        rc = launch_seed_clear.clear_launch_seed(parsed)
    assert rc == 0
    cleared: dict[str, Any] = json.loads(buf.getvalue())
    assert cleared["ok"] is True and cleared["cleared"] is True and cleared["handoff_id"] is None
    assert state.peek(path) is None
