"""Resume preference intent remains stable through plugin preparation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import __main__ as core
from agent_worktrees import agent_policy, bridge_acquisition_launch, config, embody_completion
from agent_worktrees import handoff_cli, profile_assignment, sessions, tracking
from agent_worktrees.launch_preflight import LaunchPreflight
from agent_worktrees.tracking_lifecycle import create_new_record


@pytest.fixture
def subject(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str | None]:
    directory = tmp_path / "records"
    work_dir = tmp_path / "checkout"
    work_dir.mkdir()
    configuration = config.Config(
        srcroot=str(tmp_path), machine="test", platform=config.detect_platform(),
        repo_name="example", repos={"example": config.RepoConfig(
            anchor=str(tmp_path), worktree_root=str(tmp_path),
        )},
    )
    create_new_record(
        "wt-model", "worktree/wt-model", str(work_dir), "example", "test",
        configuration.platform, directory,
    )
    monkeypatch.setattr(config, "tracking_dir", lambda: directory)
    monkeypatch.setattr(config, "load_config", lambda: configuration)
    monkeypatch.setattr(agent_policy, "require", lambda *a, **k: None)
    monkeypatch.setattr(core, "_preflight_launch", lambda *a, **k: LaunchPreflight())
    monkeypatch.setattr(core, "_build_env", lambda *a, **k: {})
    monkeypatch.setattr(core, "_repo_session_env", lambda *a, **k: {})
    monkeypatch.setattr(core, "_launch_profile_selection", lambda *a, **k:
                        profile_assignment.LaunchProfileSelection(profile=None))
    monkeypatch.setattr(sessions, "has_mux_session", lambda *a: False)
    from agent_remote_driver.mux_observation_types import Observation
    from agent_worktrees import dead_pane_recovery

    monkeypatch.setattr(
        dead_pane_recovery,
        "observe_psmux_many",
        lambda names, **_k: {name: Observation("absent") for name in names},
    )
    head: list[str | None] = ["history"]
    monkeypatch.setattr(sessions, "resolve_resume_target", lambda *a: head[0])
    return head


@pytest.mark.parametrize("recovery", [False, True])
def test_embody_passes_resume_intent_before_late_native_argument(
    subject: list[str | None], monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], recovery: bool,
) -> None:
    seen: list[object] = []

    def build(*args: Any, **kwargs: Any) -> list[str]:
        seen.append(kwargs["resume_session"])
        return ["copilot"]

    monkeypatch.setattr(core, "_build_launch_cmd", build)
    args = argparse.Namespace(
        worktree_id="wt-model", new=False, codename=None, anchor=False,
        dry_run=True, recovery=recovery,
    )
    assert handoff_cli._cmd_embody(args, {}) == 0
    assert seen == ["history"]
    assert "--resume=history" in json.loads(capfd.readouterr().out)["cmd"]


@pytest.mark.parametrize("before,after", [(None, "history"), ("history", None)])
def test_embody_rejects_resume_fresh_transition_before_startup_text(
    subject: list[str | None], monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], before: str | None, after: str | None,
) -> None:
    subject[0] = before
    monkeypatch.setattr(core, "_build_launch_cmd", lambda *a, **k: ["copilot"])

    def prepare(*args: Any, **kwargs: Any) -> tuple[None, Any]:
        subject[0] = after
        return None, lambda: None

    monkeypatch.setattr(bridge_acquisition_launch, "prepare_plugins", prepare)
    monkeypatch.setattr(embody_completion, "prepare_startup_seed",
                        lambda *a, **k: pytest.fail("No startup text may be staged"))
    monkeypatch.setattr(sessions, "mux_new_session",
                        lambda *a, **k: pytest.fail("No process may start"))
    args = argparse.Namespace(
        worktree_id="wt-model", new=False, codename=None, anchor=False,
        dry_run=False, seed="next turn",
    )
    assert handoff_cli._cmd_embody(args, {}) == 3
    assert "Head changed after profile selection" in json.loads(capfd.readouterr().out)["error"]
    assert tracking.load_record(config.tracking_dir() / "wt-model.yaml").pending_seed is None
