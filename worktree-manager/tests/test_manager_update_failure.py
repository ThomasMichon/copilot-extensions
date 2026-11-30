"""A Manager failure must survive a successful plugin update."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import update_telemetry as ut
from worktree_manager import engine_client, manager_update_check, self_install, update_events
from worktree_manager.update_orchestration import run_update_steps


@pytest.mark.parametrize("telemetry", [True, False])
def test_manager_failure_survives_successful_plugin_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    telemetry: bool,
) -> None:
    for key in (ut.ENV_RUN_ID, ut.ENV_EVENTS, ut.ENV_OWNER):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(ut.ENV_HOME, str(tmp_path))
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    if not telemetry:
        monkeypatch.setattr(update_events, "_ut", None)
    reason = "release validation failed"
    monkeypatch.setattr(self_install, "self_update", Mock(return_value=self_install.SelfUpdateResult(
        action="error", reason=reason,
    )))
    monkeypatch.setattr(manager_update_check, "invalidate", Mock())
    engine = Mock(return_value=0)
    monkeypatch.setattr(engine_client, "run_engine_passthrough", engine)

    run = update_events.UpdateRun()
    assert run.finish(run_update_steps([], run, version="1.0")) == 1
    engine.assert_called_once_with(None, ["update", "--no-manager"])
    assert reason in capsys.readouterr().err
    if telemetry:
        status = json.loads((tmp_path / "update-status.json").read_text(encoding="utf-8"))
        assert status["run"]["outcome"] == "command_failed"
        assert status["last_failure"]["summary"].startswith("manager: command_failed")
