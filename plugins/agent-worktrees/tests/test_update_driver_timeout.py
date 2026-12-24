"""Focused regressions for full-suite vs targeted update-driver runner ceilings."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest

from agent_worktrees import config as cfg, update_cli, update_driver_cli as boundary


def _args(**values: object) -> argparse.Namespace:
    fields: dict[str, object] = dict(
        force=False, no_anchor_sync=False, no_prune_pivots=False,
        recreate_venv=False, skip_modules=None, no_manager=False,
        detach=False, wait=False, supervised_debug=False, request_status=None,
        auth_report=False, json=False, force_runtime=None,
        target=None, phase=None,
    )
    return argparse.Namespace(**{**fields, **values})


@pytest.mark.parametrize("overrides,expected_timeout", [
    ({}, 12000.0),
    ({"force": True}, 12000.0),
    ({"no_manager": True}, 7200.0),
    ({"target": "agent-bridge"}, 7200.0),
    ({"phase": "preflight"}, 7200.0),
])
def test_engine_update_request_scales_runner_timeout_for_full_suite_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    overrides: dict[str, object], expected_timeout: float,
) -> None:
    import update_driver
    from agent_worktrees import project_update_controller
    from update_driver.authority import UpdateAuthority

    seen: dict[str, Any] = {}
    request = SimpleNamespace(
        id="synthetic-request", state="pending", exit_code=None, error=None,
        log_path=tmp_path / "update.log",
    )

    def enqueue(spec: Any, *, runner: Any) -> SimpleNamespace:
        seen["spec"], seen["runner"] = spec, runner
        return request

    def wait(request_id: str, **_kwargs: object) -> SimpleNamespace:
        seen["wait"] = request_id
        return SimpleNamespace(**{**vars(request), "state": "completed", "exit_code": 4})

    def forbidden(*_args: object, **_kwargs: object) -> NoReturn:
        pytest.fail("ordinary caller entered the update executor")

    monkeypatch.setattr(update_driver, "borrowed_custody", lambda: None)
    monkeypatch.setattr(update_driver, "current_authority", lambda **_kwargs: UpdateAuthority())
    monkeypatch.setattr(
        update_driver, "runtime_command",
        lambda module, args=(): (("/synthetic/python", "-m", module, *args), {}),
    )
    monkeypatch.setattr(update_driver, "enqueue", enqueue)
    monkeypatch.setattr(update_driver, "ensure_worker", lambda *args, **kwargs: None)
    monkeypatch.setattr(update_driver, "wait", wait)
    monkeypatch.setattr(cfg, "active_project", lambda: "example")
    monkeypatch.setattr(cfg, "install_dir", lambda: tmp_path / ".agent-worktrees")
    monkeypatch.setattr(project_update_controller, "probe_for_submission", lambda *_a, **_kw: False)
    monkeypatch.setattr(update_cli, "cmd_update", forbidden)

    assert boundary.cmd_update_request(_args(**overrides)) == 4
    assert seen["runner"].timeout == expected_timeout
