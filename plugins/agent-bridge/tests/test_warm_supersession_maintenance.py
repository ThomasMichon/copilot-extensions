"""Warm-supersession predecessor tracking and maintenance-loop unfencing tests."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from zdd import process_exit, routing
from zdd.routing import Endpoint

from agent_bridge import app as app_module
from agent_bridge.app import _retire_previous_daemon
from agent_bridge.client import BridgeClient, BridgeConnectionError


class _FakePredecessorClient:
    def __init__(
        self,
        drain_result: dict[str, Any] | None = None,
        *,
        on_drain: Callable[[], None] | None = None,
        drain_error: Exception | None = None,
        undrain_error: Exception | None = None,
    ) -> None:
        self.drain_result = drain_result or {"drained": True, "mode": "warm"}
        self.on_drain = on_drain
        self.drain_error = drain_error
        self.undrain_error = undrain_error

    def drain(self, **_kwargs: Any) -> dict[str, Any]:
        if self.on_drain is not None:
            self.on_drain()
        if self.drain_error is not None:
            raise self.drain_error
        return self.drain_result

    def shutdown(self) -> dict[str, Any]:
        return {"shutting_down": True}

    def undrain(self) -> dict[str, Any]:
        if self.undrain_error is not None:
            raise self.undrain_error
        return {"draining": False}


def _fake_app() -> FastAPI:
    return cast(
        FastAPI,
        SimpleNamespace(
            state=SimpleNamespace(
                auth_token="test-token",
                cold_recovery_ready=False,
                cold_predecessor=None,
                ready=True,
                session_manager=None,
            )
        ),
    )


def _publish_pair(tmp_path: Path) -> tuple[Endpoint, Endpoint]:
    old = routing.publish_active(
        tmp_path,
        bind="127.0.0.1",
        port=41001,
        pid=101,
        version="old",
    )
    successor, previous = routing.publish_active_with_previous(
        tmp_path,
        bind="127.0.0.1",
        port=41002,
        pid=202,
        version="new",
        demote_existing=True,
    )
    assert previous == old
    return successor, previous


@pytest.mark.asyncio
async def test_warm_supersession_with_pinned_predecessor_unfences_cold_recovery_on_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    successor, previous = _publish_pair(tmp_path)
    previous = replace(previous, process_start_time="birth-101")
    exited = False

    class Reference:
        def wait(self, timeout: float) -> bool:
            assert timeout == 0
            return exited

        def close(self) -> None:
            pass

    monkeypatch.setattr(process_exit, "open_process", lambda *_a, **_kw: Reference())
    monkeypatch.setattr(process_exit, "observe_original_exit", lambda *_a, **_kw: exited)
    app = _fake_app()

    await _retire_previous_daemon(
        app,
        previous,
        successor,
        make_client=lambda _ep: cast(BridgeClient, _FakePredecessorClient()),
    )
    assert app.state.cold_predecessor == previous
    assert app.state.cold_recovery_ready is False

    # Predecessor exits shortly after shutdown; next heartbeat recovery unfences maintenance.
    exited = True
    await app_module._recover_owned_cold(app, successor, automatic=True)
    assert app.state.cold_recovery_ready is True


@pytest.mark.asyncio
async def test_warm_supersession_without_birth_evidence_respects_ownership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    successor, previous = _publish_pair(tmp_path)
    previous = replace(previous, process_start_time=None)
    app = _fake_app()

    # Still active owner -> recover_owned_cold sets cold_recovery_ready = True.
    await _retire_previous_daemon(
        app,
        previous,
        successor,
        make_client=lambda _ep: cast(BridgeClient, _FakePredecessorClient()),
    )
    assert app.state.cold_recovery_ready is True

    # If a newer daemon publishes during drain, the demoted successor must stay fenced.
    demoted_app = _fake_app()

    def publish_newer() -> None:
        routing.publish_active(
            tmp_path,
            bind="127.0.0.1",
            port=41003,
            pid=303,
            version="newer",
            demote_existing=True,
        )

    await _retire_previous_daemon(
        demoted_app,
        previous,
        successor,
        make_client=lambda _ep: cast(
            BridgeClient, _FakePredecessorClient(on_drain=publish_newer)
        ),
    )
    assert demoted_app.state.cold_recovery_ready is False


@pytest.mark.asyncio
async def test_drain_failure_retains_cold_predecessor_and_restore_clears_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    successor, previous = _publish_pair(tmp_path)
    previous = replace(previous, process_start_time="birth-101")

    class Reference:
        def wait(self, _timeout: float) -> bool:
            return False

        def close(self) -> None:
            pass

    monkeypatch.setattr(process_exit, "open_process", lambda *_a, **_kw: Reference())
    app = _fake_app()

    await _retire_previous_daemon(
        app,
        previous,
        successor,
        make_client=lambda _ep: cast(
            BridgeClient,
            _FakePredecessorClient(
                drain_error=BridgeConnectionError("unreachable"),
                undrain_error=BridgeConnectionError("unreachable"),
            ),
        ),
    )
    assert app.state.cold_predecessor == previous

    def restore_previous() -> None:
        routing.publish_active(
            tmp_path,
            bind=previous.bind,
            port=previous.port,
            pid=previous.pid,
            version=previous.version,
            demote_existing=True,
        )

    await _retire_previous_daemon(
        app,
        previous,
        successor,
        make_client=lambda _ep: cast(
            BridgeClient, _FakePredecessorClient(on_drain=restore_previous)
        ),
    )
    assert app.state.cold_predecessor is None
