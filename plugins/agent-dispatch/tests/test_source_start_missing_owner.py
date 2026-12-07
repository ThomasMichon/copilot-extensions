from __future__ import annotations

import os
from pathlib import Path
from types import TracebackType
from typing import Any

import pytest


@pytest.mark.parametrize("manual", [False, True])
def test_missing_start_does_not_request_predecessor_retirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool,
) -> None:
    from agent_dispatch import client, source_start
    from agent_dispatch.config import Config
    from zdd import cutover, diagnostics, routing

    config = Config(host="127.0.0.1", db_path=str(tmp_path / "tasks.db"))
    pid = os.getpid()
    birth = diagnostics.process_start_time(pid)
    assert birth is not None
    self_retire: dict[str, bool] = (
        {"enabled": False, "armed": False}
        if manual else {"enabled": True, "armed": False}
    )
    routing.publish_active(
        tmp_path, bind="127.0.0.1", port=43123, pid=pid,
        version="older", process_start_time=birth,
    )
    health: dict[str, Any] = {
        "status": "ok", "version": "older", "data_auth_required": False,
        "runtime_config_identity": source_start.config_identity(config),
        "slot": {
            "pid": pid, "process_start_time": birth, "role": "active",
            "self_retire": self_retire,
        },
    }

    class Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> Client:
            return self

        def __exit__(
            self, _exc_type: type[BaseException] | None, _exc: BaseException | None,
            _traceback: TracebackType | None,
        ) -> None:
            return None

        def health(self) -> dict[str, Any]:
            return health

    captured: dict[str, object] = {}

    class CutoverResult:
        def to_dict(self) -> dict[str, bool]:
            return {"ok": True}

    class Orchestrator:
        def __init__(self, *_args: object, **kwargs: object) -> None:
            captured.update(kwargs)

        def run(self, **_kwargs: object) -> CutoverResult:
            return CutoverResult()

    def forbid_spawn(_port: int) -> None:
        pytest.fail("the existing predecessor does not need a passive spawn")

    def confirm_inactive(_table: dict[str, Any]) -> bool:
        return True

    def pick_free_port() -> int:
        return 43124

    def verify_selected() -> Path:
        return tmp_path

    monkeypatch.setattr(client, "DispatchClient", Client)
    monkeypatch.setattr(cutover, "CutoverOrchestrator", Orchestrator)
    result = source_start.run_coordinator(
        config, tmp_path, token=None, spawn_passive=forbid_spawn,
        pick_free_port=pick_free_port, timeout=1.0,
        verify_selected=verify_selected, start_if_missing=True,
        confirm_inactive=confirm_inactive,
    )

    assert result["ok"] is True
    assert "retire_failed_predecessor" not in captured
    assert captured.get("require_predecessor_retirement") is False
    assert "routing_lock_timeout" not in captured
