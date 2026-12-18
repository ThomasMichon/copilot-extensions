"""``POST /api/v1/sessions`` surfaces local launch preparation failures.

A plugin/marketplace resolution failure during local launch preparation must
reach the caller as a typed, actionable refusal and be logged at ERROR, not
escape as a bare HTTP 500 whose cause only reaches the daemon's stderr.
"""

from __future__ import annotations

import contextlib
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.local_launch_preparation import LocalLaunchPreparationError
from agent_bridge.routes import sessions as sessions_route

_AMBIGUOUS = "Installed marketplace catalog is ambiguous: example-plugins (candidates: a, b)"


class _FailingPreparationMgr:
    is_draining = False

    def start_admission(self) -> contextlib.AbstractContextManager[None]:
        return contextlib.nullcontext()

    def list_sessions(self, status: object = None) -> list[Any]:  # noqa: ARG002
        return []

    async def start_session(self, target: Any, **kwargs: Any) -> Any:  # noqa: ARG002
        raise LocalLaunchPreparationError(_AMBIGUOUS)


def test_preparation_failure_returns_typed_refusal_and_logs_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = FastAPI()
    app.state.session_manager = _FailingPreparationMgr()
    app.include_router(sessions_route.router)

    with caplog.at_level(logging.ERROR, logger=sessions_route.log.name):
        response = TestClient(app).post("/api/v1/sessions", json={})

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "local_launch_preparation_failed",
        "message": _AMBIGUOUS,
        "effect": "not_started",
    }
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors and "catalog is ambiguous" in errors[0].getMessage()
    assert errors[0].exc_info is not None


class _FailingV2KeyedMgr(_FailingPreparationMgr):
    core_v2_enabled = True

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def has_core_v2_create_key(self, creation_key: str) -> bool:  # noqa: ARG002
        return False

    async def start_keyed_v2_session(self, target: Any, **kwargs: Any) -> Any:  # noqa: ARG002
        raise self._exc


def test_workspace_creations_v2_preparation_failure_returns_typed_422(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = FastAPI()
    app.state.session_manager = _FailingV2KeyedMgr(LocalLaunchPreparationError(_AMBIGUOUS))
    app.include_router(sessions_route.router)

    with caplog.at_level(logging.ERROR):
        response = TestClient(app).post(
            "/api/v1/sessions/workspace-creations",
            json={"creation_key": "dispatch:t-1:attempt:1", "target_dir": "/tmp/wt"},
        )

    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "local_launch_preparation_failed",
        "message": _AMBIGUOUS,
        "effect": "not_started",
    }
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors and "catalog is ambiguous" in errors[0].getMessage()


def test_workspace_creations_v2_draining_returns_503() -> None:
    from agent_bridge.session_manager import DaemonDrainingError

    app = FastAPI()
    app.state.session_manager = _FailingV2KeyedMgr(DaemonDrainingError("bridge is draining"))
    app.include_router(sessions_route.router)

    response = TestClient(app).post(
        "/api/v1/sessions/workspace-creations",
        json={"creation_key": "dispatch:t-2:attempt:1", "target_dir": "/tmp/wt"},
    )

    assert response.status_code == 503
    assert "draining" in response.json()["detail"]


@pytest.mark.parametrize("existing", [False, True])
def test_keyed_v2_target_settings_refuses_before_native_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, existing: bool,
) -> None:
    manager = _FailingV2KeyedMgr(AssertionError("unsupported policy must not launch Core v2"))
    monkeypatch.setattr(manager, "has_core_v2_create_key", lambda _key: existing)
    monkeypatch.setattr(
        "agent_bridge.core_v2.transport_builder.supports_core_v2_target", lambda _target: True,
    )
    app = FastAPI()
    app.state.session_manager = manager
    app.include_router(sessions_route.router)
    response = TestClient(app).post("/api/v1/sessions/workspace-creations", json={
        "creation_key": "fixture-key", "target_dir": str(tmp_path),
        "creation_prompt": "must not run", "preference_source": "target-settings",
    })
    assert response.status_code == 422
    assert response.json()["detail"] == {
        "code": "target_preferences_unsupported",
        "message": "Core v2 keyed creation cannot apply target-settings preferences",
        "effect": "not_started",
    }
