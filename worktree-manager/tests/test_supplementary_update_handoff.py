"""After a self-update, supplementary convergence runs in the selected Manager slot."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Any

import pytest
from test_post_update_reconcile_handoff import _FakeRun, _wire_update_steps

from worktree_manager import (
    footprint_migration_shims,
    supplementary_install as supplementary,
    supplementary_update as update,
    update_orchestration,
)

_RECONCILED = json.dumps({"action": "post-update-reconcile", "ok": True, "messages": []})
_STEP = ["supplementary", update.UPDATE_STEP_COMMAND]


def _enrolled_self_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, step: subprocess.CompletedProcess[str] | Exception,
) -> tuple[_FakeRun, list[list[str]], list[str]]:
    _wire_update_steps(monkeypatch, tmp_path, action="updated")
    monkeypatch.setattr(footprint_migration_shims, "install", lambda _home: None)
    monkeypatch.setattr(update, "load_enrollment", lambda _ctx: (tmp_path, []))
    local: list[str] = []
    monkeypatch.setattr(update, "run_update_step", lambda say: local.append("local"))
    launched: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        launched.append(list(argv))
        if argv[-2:] != _STEP:
            return subprocess.CompletedProcess(argv, 0, _RECONCILED, "")
        if isinstance(step, Exception):
            raise step
        return step

    monkeypatch.setattr(subprocess, "run", fake_run)
    run = _FakeRun()
    rc = update_orchestration.run_update_steps([], run, version="0.20.35-dev1")  # type: ignore[arg-type]
    assert rc == 0
    return run, launched, local


def test_an_enrolled_self_update_converges_in_the_selected_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract = {"action": update.UPDATE_STEP_ACTION, "ok": True, "messages": ["supplementary: x: installed"]}
    completed = subprocess.CompletedProcess(_STEP, 0, "noise\n" + json.dumps(contract) + "\n", "")
    run, launched, local = _enrolled_self_update(monkeypatch, tmp_path, completed)
    assert [argv[-2:] for argv in launched][-1] == _STEP and len(launched) == 2
    assert "0.20.37-dev1" in " ".join(launched[-1])
    assert local == [] and "supplementary: x: installed" in run.messages


@pytest.mark.parametrize("unsupported", ["invalid-choice", "intro-exit-0", "oserror"])
def test_a_selected_manager_without_the_step_falls_back_to_this_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsupported: str,
) -> None:
    steps: dict[str, subprocess.CompletedProcess[str] | Exception] = {
        "invalid-choice": subprocess.CompletedProcess(
            _STEP, 2, "", "error: argument command: invalid choice: '_update-step'",
        ),
        "intro-exit-0": subprocess.CompletedProcess(
            _STEP, 0, "\n  copilot-extensions Worktree Manager\n  Running version: 0.20.30\n", "",
        ),
        "oserror": OSError("cannot launch"),
    }
    _run, _launched, local = _enrolled_self_update(monkeypatch, tmp_path, steps[unsupported])
    assert local == ["local"]


@pytest.mark.parametrize(
    "failure", ["exit-1", "timeout", "no-contract-on-failure", "exit-0-without-contract", "exit-0-wrong-action"],
)
def test_partial_child_execution_is_never_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    steps: dict[str, subprocess.CompletedProcess[str] | Exception] = {
        "exit-1": subprocess.CompletedProcess(_STEP, 1, "", "supplementary: boom"),
        "timeout": subprocess.TimeoutExpired(_STEP, 7200),
        "no-contract-on-failure": subprocess.CompletedProcess(_STEP, 3, "partial output\n", ""),
        # Output that is neither the contract nor the legacy intro may follow installation work.
        "exit-0-without-contract": subprocess.CompletedProcess(_STEP, 0, "partial installer output\n", ""),
        "exit-0-wrong-action": subprocess.CompletedProcess(_STEP, 0, '{"action": "other", "ok": true}\n', ""),
    }
    run, _launched, local = _enrolled_self_update(monkeypatch, tmp_path, steps[failure])
    assert local == []
    assert any("supplementary convergence" in line and "next update" in line for line in run.messages)


def test_without_enrollment_no_child_is_launched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update, "load_enrollment", lambda _ctx: None)

    def no_launch(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("no child expected")

    monkeypatch.setattr(subprocess, "run", no_launch)
    said: list[str] = []
    assert update.delegate_update_step(tmp_path, "1.0", None, said.append) == "not-enrolled"
    assert said == []


def test_the_update_step_command_emits_only_its_contract_on_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    ctx = supplementary.Context.for_home(tmp_path / "home", "linux")

    def step(say: Any, *, context: supplementary.Context) -> dict[str, object]:
        assert context is ctx
        print("installer chatter")
        say("supplementary: alpha: installed")
        return {"state": "ok"}

    monkeypatch.setattr(update, "run_update_step", step)
    assert supplementary.main([update.UPDATE_STEP_COMMAND], context=ctx) == supplementary.EXIT_OK
    out, err = capsys.readouterr()
    assert json.loads(out) == {
        "action": update.UPDATE_STEP_ACTION, "ok": True, "messages": ["supplementary: alpha: installed"],
        "state": "ok",
    }
    assert "installer chatter" in err
    with pytest.raises(SystemExit) as raised:
        supplementary.main([update.UPDATE_STEP_COMMAND, "--bogus"], context=ctx)
    assert raised.value.code == 2
