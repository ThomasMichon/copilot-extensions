"""Actor-free coverage of dispatch task session resolution and HTTP errors."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
import importlib.util
from pathlib import Path
import selectors
import sys
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, call, patch

import pytest

BRIDGE = Path(__file__).resolve().parents[2] / "plugins/agent-bridge/src/agent_bridge"


class _NoIOSelector(selectors.SelectSelector):
    def select(self, timeout: float | None = None) -> list[tuple[selectors.SelectorKey, int]]:
        assert timeout == 0 and not self.get_map(), "route unit must not wait for I/O"
        return []


class _InMemoryLoop(asyncio.SelectorEventLoop):
    def __init__(self) -> None:
        super().__init__(_NoIOSelector())

    # asyncio's cross-thread wakeup socket is unnecessary for these in-memory awaits.
    def _make_self_pipe(self) -> None:
        pass

    def _close_self_pipe(self) -> None:
        pass


class _HTTPException(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class _SessionInfo:
    session_id: str
    source: str


_Route = Callable[[str, SimpleNamespace], Coroutine[Any, Any, _SessionInfo]]


@pytest.fixture
def route(monkeypatch: pytest.MonkeyPatch) -> _Route:
    package = "_dispatch_task_session_route"
    # Load the real handler and ranking helper without importing the application or its actors.
    dependencies: dict[str, dict[str, object]] = {
        package: {},
        f"{package}.routes": {},
        "fastapi": {
            "APIRouter": lambda **_kw: SimpleNamespace(get=lambda *_a, **_kw: lambda fn: fn),
            "HTTPException": _HTTPException,
            "Request": object,
        },
        f"{package}.models": {"SessionInfo": _SessionInfo},
        f"{package}.session_manager": {"SessionManager": object},
        f"{package}.cold_store_views": {
            "cold_store_session_info": lambda sid: _SessionInfo(sid, "cold"),
            "live_registration_to_session_info": lambda sid: _SessionInfo(sid, "registered"),
        },
        f"{package}.routes.sessions": {
            "_session_info": lambda sid, _manager: _SessionInfo(sid, "bridge"),
        },
        f"{package}.routes.worktrees": {
            "_latest_session_for_worktree": lambda manager, worktree: manager.latest_for_worktree(worktree),
        },
    }
    for name, members in dependencies.items():
        dependency = ModuleType(name)
        dependency.__dict__.update(members)
        monkeypatch.setitem(sys.modules, name, dependency)

    for name, path in (
        (f"{package}.dispatch_task_resolution", BRIDGE / "dispatch_task_resolution.py"),
        (f"{package}.routes.dispatch_tasks", BRIDGE / "routes" / "dispatch_tasks.py"),
    ):
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: 123.0))
    handler: _Route = module.get_dispatch_task_session
    return handler


@pytest.fixture
def state() -> SimpleNamespace:
    return SimpleNamespace(
        resolver=SimpleNamespace(
            refresh_provider_resolvers=Mock(),
            namespace_resolvers={"dispatch": object()},
            resolve_async=AsyncMock(),
        ),
        session_manager=SimpleNamespace(
            get_session=Mock(return_value=None),
            fetch_cold_store_session=AsyncMock(return_value=None),
            latest_for_worktree=Mock(return_value=None),
        ),
        db=SimpleNamespace(
            get_live_session=Mock(return_value=None),
            current_represented_session_for_worktree=Mock(return_value=None),
        ),
    )


def _target(
    state: SimpleNamespace, task: object, *, attachments: object = None,
    target_type: str = "local", worktree_id: str | None = None,
) -> None:
    state.resolver.resolve_async.return_value = SimpleNamespace(
        type=target_type, worktree_id=worktree_id,
        venue={"task": task, "attachments": attachments},
    )


def _dispatch(route: _Route, state: SimpleNamespace) -> _SessionInfo:
    with patch.object(asyncio.events, "new_event_loop", _InMemoryLoop):
        return asyncio.run(route("task-1", SimpleNamespace(app=SimpleNamespace(state=state))))


@pytest.mark.parametrize("target_type", ["local", "session"], ids=["local", "headless"])
def test_current_owner_wins_over_attachment_history(
    route: _Route, state: SimpleNamespace, target_type: str,
) -> None:
    _target(
        state, {"status": "completed", "owner_session_id": "current"}, target_type=target_type,
        attachments=[{"session_id": "previous"}],
    )
    state.session_manager.get_session.side_effect = {"current": "current", "previous": "previous"}.get

    assert _dispatch(route, state) == _SessionInfo("current", "bridge")
    state.resolver.refresh_provider_resolvers.assert_called_once_with()
    state.resolver.resolve_async.assert_awaited_once_with("dispatch:task-1")
    state.session_manager.get_session.assert_called_once_with("current")
    state.session_manager.fetch_cold_store_session.assert_not_awaited()


def test_cold_store_attachment_after_current_owner_miss(route: _Route, state: SimpleNamespace) -> None:
    _target(
        state, {"owner_session_id": "missing", "target_worktree": "worktree-1"},
        attachments=[{"session_id": "archived"}, {"session_id": "older"}],
    )
    state.session_manager.fetch_cold_store_session.side_effect = {"archived": "archived"}.get

    assert _dispatch(route, state) == _SessionInfo("archived", "cold")
    assert state.session_manager.fetch_cold_store_session.await_args_list == [call("missing"), call("archived")]
    state.session_manager.latest_for_worktree.assert_not_called()


def test_current_owner_from_live_registration(route: _Route, state: SimpleNamespace) -> None:
    _target(state, {"owner_session_id": "interactive"})
    state.db.get_live_session.side_effect = {"interactive": "interactive"}.get

    assert _dispatch(route, state) == _SessionInfo("interactive", "registered")
    state.session_manager.fetch_cold_store_session.assert_awaited_once_with("interactive")
    state.db.get_live_session.assert_called_once_with("interactive")


def test_worktree_bridge_session_beats_live_registration(route: _Route, state: SimpleNamespace) -> None:
    _target(state, {"target_worktree": "worktree-1"}, attachments="malformed", worktree_id="other")
    state.session_manager.latest_for_worktree.side_effect = {"worktree-1": "latest"}.get

    assert _dispatch(route, state) == _SessionInfo("latest", "bridge")
    state.db.current_represented_session_for_worktree.assert_not_called()


def test_live_registration_fallback_uses_resolved_worktree(route: _Route, state: SimpleNamespace) -> None:
    _target(state, {}, worktree_id="worktree-1")
    state.db.current_represented_session_for_worktree.return_value = "interactive"
    state.db.get_live_session.side_effect = {"interactive": "interactive"}.get

    assert _dispatch(route, state) == _SessionInfo("interactive", "registered")
    state.session_manager.latest_for_worktree.assert_called_once_with("worktree-1")
    state.db.current_represented_session_for_worktree.assert_called_once_with("worktree-1", now=123.0)


@pytest.mark.parametrize(
    ("error", "detail"),
    [
        pytest.param(KeyError("provider internals"), "dispatch task task-1 not found", id="unknown"),
        pytest.param(ValueError("provider internals"), "no resolvable session for dispatch task task-1", id="bad-state"),
        pytest.param(None, "no resolvable session for dispatch task task-1", id="unresolvable"),
    ],
)
def test_unresolvable_dispatch_task_is_404(
    route: _Route, state: SimpleNamespace, error: Exception | None, detail: str,
) -> None:
    _target(state, {"owner_session_id": "missing", "target_worktree": "worktree-1"})
    state.resolver.resolve_async.side_effect = error

    with pytest.raises(_HTTPException) as exc:
        _dispatch(route, state)
    assert (exc.value.status_code, exc.value.detail) == (404, detail)


def test_malformed_task_payload_is_502_without_provider_details(route: _Route, state: SimpleNamespace) -> None:
    _target(state, "provider internals")

    with pytest.raises(_HTTPException) as exc:
        _dispatch(route, state)
    assert (exc.value.status_code, exc.value.detail) == (
        502, "agent-dispatch coordinator returned an unexpected response",
    )
    state.session_manager.get_session.assert_not_called()


@pytest.mark.parametrize("missing", ["registry", "provider"])
def test_unavailable_dispatch_provider_is_503(route: _Route, state: SimpleNamespace, missing: str) -> None:
    resolver = state.resolver
    if missing == "registry":
        del state.resolver
    else:
        resolver.namespace_resolvers.clear()

    with pytest.raises(_HTTPException) as exc:
        _dispatch(route, state)
    assert exc.value.status_code == 503
    resolver.resolve_async.assert_not_awaited()
