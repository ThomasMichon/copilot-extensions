"""Report the failed Manager step without masking an engine failure."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import update_telemetry as ut
from worktree_manager import engine_client, manager_update_check, self_install, update_events
from worktree_manager.update_orchestration import run_update_steps


@pytest.mark.parametrize("telemetry", [True, False])
@pytest.mark.parametrize("cutover_failed", [False, True])
@pytest.mark.parametrize(("engine_rc", "outcome"), [
    (0, "command_failed"), (1, "command_failed"), (2, "command_failed"),
    (3, "configuration_limitation"), (4, "auth_required"), (5, "blocked_by_lock"),
    (6, "timeout"), (130, "command_failed"),
])
def test_manager_failure_and_engine_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    telemetry: bool, engine_rc: int, outcome: str, cutover_failed: bool,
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
    result = (
        self_install.SelfUpdateResult(action="updated", cutover={"action": "error", "error": reason})
        if cutover_failed else self_install.SelfUpdateResult(action="error", reason=reason)
    )
    monkeypatch.setattr(self_install, "self_update", Mock(return_value=result))
    monkeypatch.setattr(manager_update_check, "invalidate", Mock())
    engine = Mock(return_value=engine_rc)
    monkeypatch.setattr(engine_client, "run_engine_passthrough", engine)

    run = update_events.UpdateRun()
    expected_rc = engine_rc or 1
    assert run.finish(run_update_steps([], run, version="1.0")) == expected_rc
    engine.assert_called_once_with(None, ["update", "--no-manager"])
    assert reason in capsys.readouterr().err
    if telemetry:
        status = json.loads((tmp_path / "update-status.json").read_text(encoding="utf-8"))
        assert status["run"]["exit_code"] == expected_rc
        assert status["run"]["outcome"] == status["last_failure"]["outcome"] == outcome
        assert status["run"]["phases"][0]["outcome"] == "command_failed"
        if engine_rc == 0:
            assert status["last_failure"]["summary"].startswith("manager: command_failed")
        else:
            assert any(row["component"] == "manager" and reason in row["summary"]
                       for row in status["advisories"])
