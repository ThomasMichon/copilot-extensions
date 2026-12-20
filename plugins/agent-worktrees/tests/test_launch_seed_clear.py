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
    embody_completion, launch_seed_clear, launch_seed_state as state,
    locks, output, status_monitor_runtime, tracking, tracking_write,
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
    monkeypatch.setattr(status_monitor_runtime, "_status_monitor_enabled", lambda: False)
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


def test_launch_seed_clear_dry_run_is_read_only_and_creates_no_lock_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _make_record(tmp_path, monkeypatch, wt_id="wt-preview")
    staged = state.stage(path, kind="new", text="stale preview seed")
    assert staged is not None
    receipt = state.take(path, seed_id=staged.seed_id, kind="new")
    handoff_id = str(receipt["seed"]["handoff_id"])
    lock_sidecar = path.with_suffix(".lock")
    lock_sidecar.unlink(missing_ok=True)

    parser = main_mod.build_parser()
    parsed = parser.parse_args([
        "launch-seed-clear", "--worktree-id", "wt-preview", "-n", "--json",
    ])
    assert parsed.dry_run is True
    with output.capture_json_output() as buf:
        rc = launch_seed_clear.clear_launch_seed(parsed)
    assert rc == 0
    preview: dict[str, Any] = json.loads(buf.getvalue())
    assert preview == {
        "version": 1,
        "ok": True,
        "dry_run": True,
        "worktree_id": "wt-preview",
        "would_clear": True,
        "seed_id": staged.seed_id,
        "kind": "new",
        "handoff_id": handoff_id,
    }
    assert state.state_path(path).is_file()
    assert not lock_sidecar.exists()


def test_launch_seed_clear_refuses_concurrent_replacement_over_real_daemon_and_legacy_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _make_record(tmp_path, monkeypatch, wt_id="wt-race")
    old = state.stage(path, kind="new", text="old seed")
    assert old is not None
    state.take(path, seed_id=old.seed_id, kind="new")

    server = tracking_write.start_server(tracking_write.compute)
    server.start()
    endpoint = tracking_write.rendezvous_fields(server)
    monkeypatch.setattr(locks, "read_lock", lambda *a: endpoint)
    monkeypatch.setattr(tracking_write, "run_direct", lambda *a, **k: pytest.fail("daemon required"))
    try:
        assert endpoint["tracking_write_verb_versions"]["launch_seed_remove"] == 5
        assert "launch_seed_clear" in endpoint["tracking_write_verbs"]

        real_clear = state.clear

        def replace_before_clear(yaml_path: Path, **kwargs: Any) -> dict[str, Any]:
            # Simulate another writer replacing the seed between peek() and locked daemon clear().
            state.remove(yaml_path, remove_record=False)
            state.stage(yaml_path, kind="new", text="concurrent fresh unclaimed seed")
            return real_clear(yaml_path, **kwargs)

        monkeypatch.setattr(state, "clear", replace_before_clear)
        with output.capture_json_output() as buf:
            rc = launch_seed_clear.clear_launch_seed(argparse.Namespace(
                worktree_id="wt-race", handoff_id=None, include_unclaimed=False, dry_run=False, json=True,
            ))
        assert rc == 3
        err: dict[str, Any] = json.loads(buf.getvalue())
        assert "no unconfirmed handoff_id" in err["error"]
        surviving = state.peek(path)
        assert surviving is not None and surviving.text == "concurrent fresh unclaimed seed"
    finally:
        server.close()

    # Guarded clear must never dial an older live daemon that lacks launch_seed_clear,
    # even when it advertises only unrelated tracking verbs or omits the verb list.
    monkeypatch.setattr(state, "clear", real_clear)
    monkeypatch.setattr(
        tracking_write, "_send_tracking_write_request",
        lambda *a, **k: pytest.fail("launch_seed_clear reached an incompatible legacy daemon"),
    )
    legacy_monitors: tuple[dict[str, Any], ...] = (
        {
            "tracking_write_endpoint": "127.0.0.1:49152",
            "tracking_write_token": "fixture-token",
            "tracking_write_verbs": ["launch_seed_remove"],
            "tracking_write_verb_versions": {"launch_seed_remove": 5},
        },
        {
            "tracking_write_endpoint": "127.0.0.1:49152",
            "tracking_write_token": "fixture-token",
            "tracking_write_verbs": ["update_status"],
        },
        {
            "tracking_write_endpoint": "127.0.0.1:49152",
            "tracking_write_token": "fixture-token",
        },
    )
    for legacy_monitor in legacy_monitors:
        def _read_legacy(*_a: Any, m: dict[str, Any] = legacy_monitor) -> dict[str, Any]:
            return m
        monkeypatch.setattr(locks, "read_lock", _read_legacy)
        with pytest.raises(ValueError, match="launch_seed_clear requires verb version 1"):
            state.clear(path, require_handoff=True)


def test_unseeded_embody_completion_skips_claim_while_new_launch_holds_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace
    from agent_worktrees import launch_admission, profile_assignment

    path = _make_record(tmp_path, monkeypatch, wt_id="wt-admit")
    staged = state.stage(path, kind="new", text="retained stale seed")
    assert staged is not None
    state.take(path, seed_id=staged.seed_id, kind="new")
    record = tracking.load_record(path)
    assert state.creation_text(path, record) is None

    # Hold launch admission as the newly spawned admission-only launcher does while
    # Copilot is starting; complete_launch must succeed (exit 0) without failing on claim.
    with launch_admission.guard(path), output.capture_json_output() as buf:
        rc = embody_completion.complete_launch(
            argparse.Namespace(fresh=True, verify_timeout=0.0, seed_ready_timeout=1.0),
            wt_id="wt-admit",
            work_dir=record.worktree_path,
            record=record,
            acquisition=None,
            deferred={},
            explicit_seed=False,
            seed=None,
            prepared_context=None,
            resume_target=None,
            driver=None,
            selection=profile_assignment.LaunchProfileSelection(profile=None),
            result={"ok": True, "created": True, "session": "wt-wt-admit", "new_pane": "%1"},
            cfg=cfg,
            sessions=SimpleNamespace(mux_session_name=lambda wid: f"wt-{wid}"),
            output=output,
            launch_seed_state=state,
            tracking_write=tracking_write,
            profile_assignment=profile_assignment,
            clock=SimpleNamespace(),
            native_seed_id=None,
        )
    assert rc == 0
    payload: dict[str, Any] = json.loads(buf.getvalue())
    assert payload["ok"] is True and payload["created"] is True and payload["seeded"] is False
    retained = state.peek(path, read_only=True)
    assert retained is not None and retained.seed_id == staged.seed_id and retained.handoff_id is not None

