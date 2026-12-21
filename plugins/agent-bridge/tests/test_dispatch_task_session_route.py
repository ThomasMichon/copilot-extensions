"""Integration tests for GET /api/v1/dispatch-tasks/{id}/session.

*resolve-by-any-origin-reference* (``agent-dispatch-session-worktree-history``
Phase 2, rewired for Phase 2.5a/#3389): a dispatch-task reference resolves to
the same session a direct session-id/worktree-id lookup would give, through
the existing live-then-cold-store resolver plus a worktree-scoped fallback.
The agent-dispatch coordinator is no longer reached over HTTP by this route
at all -- it's mocked here as a registered ``dispatch:`` namespace resolver
(the same process-boundary seam agent-codespaces/agent-containers already
use), so these tests exercise only the route's own resolution/fallback
logic, never an HTTP client.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from pathlib import Path
import time
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge.agent_registry_namespace import CliNamespaceResolver
from agent_bridge.agent_registry_common import NamespaceAgentInfo
from agent_bridge.app import create_app
from agent_bridge.cold_store import ColdStoreSession
from agent_bridge.models import ServiceConfig
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import PluginRef, SpawnTarget


@pytest.fixture(autouse=True)
def _isolate_local_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_INSTALL_DIR", raising=False)
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )


@pytest.fixture
def dispatch_cwd(tmp_path: Path) -> Path:
    checkout = tmp_path / "worktree"
    # Keep hosting policy local to the fixture even if pytest runs inside a checkout.
    (checkout / ".git").mkdir(parents=True)
    return checkout


@pytest.fixture
def app(tmp_path: Path, dispatch_cwd: Path) -> FastAPI:
    cfg = ServiceConfig(port=0, bind="127.0.0.1", db_path=str(tmp_path / "test.db"))
    app = create_app(config=cfg, token="test-token")
    app.state.dispatch_cwd = str(dispatch_cwd)
    return app


@pytest.fixture
def client(app: FastAPI) -> Iterator[TestClient]:
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {app.state.auth_token}"
        yield c


def _live_session(app: FastAPI, sid: str, worktree_id: str = "wt-1") -> None:
    mgr: SessionManager = app.state.session_manager
    target = SpawnTarget(type="local", cwd=app.state.dispatch_cwd, worktree_id=worktree_id)
    session = Session(sid, "calm-lake", target, "test-agent")
    session.status = SessionStatus.IDLE
    mgr._sessions[sid] = session


class _FakeDispatchResolver(CliNamespaceResolver):
    """Stands in for agent-dispatch's own `namespace-resolve` CLI seam."""

    def __init__(self, target: SpawnTarget, *, error: KeyError | ValueError | None = None) -> None:
        super().__init__("dispatch", "agent-dispatch")
        self._target = target
        self._error = error

    async def ensure_ready(self, name: str) -> None:
        return None

    async def list(self, *, timeout: float | None = None) -> list[NamespaceAgentInfo]:
        return []

    async def resolve(
        self, name: str, *, extra_plugins: Sequence[PluginRef] = (),
        repo: str | None = None, repo_remote: str | None = None,
    ) -> SpawnTarget:
        if self._error is not None:
            raise self._error
        return self._target


def _register_dispatch(
    app: FastAPI, *, task: dict[str, object] | None = None,
    attachments: Sequence[dict[str, object]] = (),
    error: KeyError | ValueError | None = None,
) -> None:
    target = SpawnTarget(
        type="local",
        cwd=app.state.dispatch_cwd,
        venue={"task": task, "attachments": list(attachments)},
    )
    app.state.resolver.register_namespace_resolver(_FakeDispatchResolver(target, error=error))


def test_resolves_current_owner_live_session(app: FastAPI, client: TestClient) -> None:
    _live_session(app, "session-current")
    _register_dispatch(app, task={"owner_session_id": "session-current"})

    resp = client.get("/api/v1/dispatch-tasks/task-1/session")
    assert resp.status_code == 200
    assert resp.json()["session_id"] == "session-current"


def test_resolves_completed_headless_task_via_session_type_spawn_target(
    app: FastAPI, client: TestClient,
) -> None:
    """A completed headless task can be inspected without an execution directory."""
    _live_session(app, "session-headless")
    target = SpawnTarget(
        type="session",
        venue={"task": {"status": "completed", "owner_session_id": "session-headless"}},
    )
    app.state.resolver.register_namespace_resolver(_FakeDispatchResolver(target))

    resp = client.get("/api/v1/dispatch-tasks/task-headless/session")
    assert resp.status_code == 200
    assert resp.json()["session_id"] == "session-headless"


def test_falls_through_to_attachment_history_when_owner_has_nothing_live(
    app: FastAPI, client: TestClient,
) -> None:
    """A released task has no live current owner -- its most recent detached
    session is still individually resolvable via cold-store."""
    mgr: SessionManager = app.state.session_manager
    cold = ColdStoreSession(session_id="session-old", status="ended")
    mgr.set_resolver(_ColdStoreResolver(cold))
    _register_dispatch(
        app,
        task={"owner_session_id": None},
        attachments=[{"session_id": "session-old"}],
    )

    resp = client.get("/api/v1/dispatch-tasks/task-2/session")
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "session-old"
    assert body["at_rest"] is True


def test_falls_back_to_worktree_latest_session_when_no_candidate_resolves(
    app: FastAPI, client: TestClient,
) -> None:
    """No owner, no attachment history hit -- but the task's target worktree
    still has its own known (live) bridge session."""
    _live_session(app, "session-in-worktree", worktree_id="wt-42")
    _register_dispatch(
        app,
        task={"owner_session_id": None, "target_worktree": "wt-42"},
        attachments=[],
    )

    resp = client.get("/api/v1/dispatch-tasks/task-3/session")
    assert resp.status_code == 200
    assert resp.json()["session_id"] == "session-in-worktree"


def test_resolves_owner_session_from_live_registration_registry(
    app: FastAPI, client: TestClient,
) -> None:
    """A CLI-embodied task's owner_session_id is a real ACP id registered in
    the *live-sessions* registry (an interactive CLI session the bridge
    represents but does not own), not bridge-owned SessionManager or the
    cold-store provider -- this must still resolve, not 404."""
    db = app.state.db
    db.register_live_session(
        "11111111-1111-1111-1111-111111111111",
        machine="test-machine", cwd=app.state.dispatch_cwd, worktree_id="wt-embody",
        repo="example-repo", branch="main", pid=123, role=None,
        now=1000.0,
    )
    _register_dispatch(
        app,
        task={"owner_session_id": "11111111-1111-1111-1111-111111111111"},
    )

    resp = client.get("/api/v1/dispatch-tasks/task-embody/session")
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "11111111-1111-1111-1111-111111111111"
    assert body["durable_session_id"] == "11111111-1111-1111-1111-111111111111"
    assert body["acp_session_id"] == "11111111-1111-1111-1111-111111111111"


def test_falls_back_to_worktree_latest_live_registration(
    app: FastAPI, client: TestClient,
) -> None:
    """No owner, no attachment history hit, no bridge-owned worktree
    session -- but the task's target worktree has a current *interactive*
    CLI session registered."""
    db = app.state.db
    db.register_live_session(
        "22222222-2222-2222-2222-222222222222",
        machine="test-machine", cwd=app.state.dispatch_cwd, worktree_id="wt-embody-2",
        repo="example-repo", branch="main", pid=456, role=None,
        now=time.time(),
    )
    _register_dispatch(
        app,
        task={"owner_session_id": None, "target_worktree": "wt-embody-2"},
        attachments=[],
    )

    resp = client.get("/api/v1/dispatch-tasks/task-embody-2/session")
    assert resp.status_code == 200
    assert resp.json()["session_id"] == "22222222-2222-2222-2222-222222222222"


def test_no_resolvable_session_is_404_not_error(app: FastAPI, client: TestClient) -> None:
    _register_dispatch(
        app,
        task={"owner_session_id": None, "target_worktree": "wt-gone"},
        attachments=[],
    )

    resp = client.get("/api/v1/dispatch-tasks/task-4/session")
    assert resp.status_code == 404


def test_unknown_task_is_404(app: FastAPI, client: TestClient) -> None:
    _register_dispatch(app, error=KeyError("does-not-exist"))

    resp = client.get("/api/v1/dispatch-tasks/does-not-exist/session")
    assert resp.status_code == 404


def test_bad_state_task_degrades_to_404_not_error(app: FastAPI, client: TestClient) -> None:
    """A task not yet bound to a worktree (or cross-machine) is a legitimate,
    expected degrade -- never a hard error."""
    _register_dispatch(app, error=ValueError("not bound to a worktree"))

    resp = client.get("/api/v1/dispatch-tasks/task-unbound/session")
    assert resp.status_code == 404


def test_hosting_denial_is_404_without_leaking_policy_details(
    app: FastAPI, client: TestClient, dispatch_cwd: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    policy = dispatch_cwd / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    policy.parent.mkdir(parents=True)
    policy.write_text("expose_agent: false\n", encoding="utf-8")
    _live_session(app, "session-current")
    _register_dispatch(app, task={"owner_session_id": "session-current"})

    with caplog.at_level("INFO", logger="agent-bridge"):
        resp = client.get("/api/v1/dispatch-tasks/task-denied/session")
    assert "expose_agent: false" in caplog.text
    assert resp.status_code == 404
    assert resp.json() == {"detail": "no resolvable session for dispatch task task-denied"}


def test_malformed_task_payload_is_502_not_leaking_exception_text(
    app: FastAPI, client: TestClient,
) -> None:
    """A resolver that returns no usable task record is an upstream error,
    not a 404 -- and the response body must not leak internals."""
    _register_dispatch(app, task=None)

    resp = client.get("/api/v1/dispatch-tasks/task-6/session")
    assert resp.status_code == 502
    assert resp.json() == {"detail": "agent-dispatch coordinator returned an unexpected response"}


def test_missing_dispatch_provider_is_503(app: FastAPI, client: TestClient) -> None:
    """No `dispatch:` namespace resolver registered at all (agent-dispatch
    not installed/running) degrades this one namespace, per
    a-la-carte-independence -- never a bridge-wide failure."""
    resp = client.get("/api/v1/dispatch-tasks/task-5/session")
    assert resp.status_code == 503


class _ColdStoreRegistry:
    def __init__(self, client: AsyncMock) -> None:
        self._client = client

    def get_client(self, capability: str) -> AsyncMock:
        return self._client


class _ColdStoreResolver:
    def __init__(self, cold_session: ColdStoreSession) -> None:
        client = AsyncMock()
        client.fetch_session.return_value = cold_session
        self.cold_store = _ColdStoreRegistry(client)
