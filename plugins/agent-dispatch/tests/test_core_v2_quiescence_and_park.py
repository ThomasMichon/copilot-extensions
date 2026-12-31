"""Reproduction and regression tests for SupervisorV2 quiescence-gated auto-suspend and parking."""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.core_v2.bridge_adapter import HttpKeyedBridgeClient
from agent_dispatch.core_v2.models import BridgeSessionBusyError, TaskStatusV2
from agent_dispatch.core_v2.store import TaskStoreV2
from agent_dispatch.core_v2.supervisor import SupervisorV2
from agent_dispatch.core_v2.supervisor_types import BridgeSessionRef, BridgeSessionStatus


class _FakeHttpResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        return None


class _QuiescenceFakeBridge:
    def __init__(self) -> None:
        self.statuses: dict[str, BridgeSessionStatus] = {}
        self.park_calls: list[tuple[str, bool]] = []
        self.park_raises_busy: bool = False
        self._seq = 0

    def ensure_session(
        self,
        *,
        dedup_key: str,
        target: str | None,
        worktree_id: str | None,
        prompt: str,
        task_id: str,
    ) -> BridgeSessionRef:
        self._seq += 1
        sid = f"v2-q-{self._seq}"
        self.statuses[sid] = BridgeSessionStatus(
            session_id=sid, state="running", pending_queue_count=0, quiescent=False, busy_reasons=("running_turn",),
        )
        return BridgeSessionRef(session_id=sid, worktree_id=worktree_id)

    def get_session_status(self, bridge_session_id: str) -> BridgeSessionStatus | None:
        return self.statuses.get(bridge_session_id)

    def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
        self.statuses.pop(bridge_session_id, None)

    def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
        return True

    def park_session(
        self, bridge_session_id: str, *, dedup_key: str, if_quiescent: bool = False,
    ) -> None:
        self.park_calls.append((bridge_session_id, if_quiescent))
        if self.park_raises_busy:
            raise BridgeSessionBusyError(f"session {bridge_session_id} busy")
        self.statuses[bridge_session_id] = BridgeSessionStatus(
            session_id=bridge_session_id, state="stopped", pending_queue_count=0, quiescent=False,
        )


def test_http_client_parses_quiescence_fields_and_raises_busy_on_409() -> None:
    recorded: list[tuple[str, str]] = []

    def fake_opener(req: Any, timeout: float) -> _FakeHttpResponse:
        recorded.append((req.get_method(), req.full_url))
        if req.get_method() == "GET" and req.full_url.endswith("/health"):
            return _FakeHttpResponse(200, json.dumps({"capabilities": {"quiescent_stop": 1}}).encode())
        if req.get_method() == "GET" and req.full_url.endswith("/sessions/v2-s1"):
            return _FakeHttpResponse(
                200,
                json.dumps({
                    "session_id": "v2-s1",
                    "status": "idle",
                    "queued_prompts": 0,
                    "quiescent": False,
                    "reattach_pending": False,
                    "active_background_tasks": ["bg-1"],
                    "active_background_shells": ["sh-1"],
                    "active_schedules": ["7"],
                    "active_subscriptions": ["sub-1"],
                    "busy_reasons": ["background_tasks", "background_shells", "active_schedules", "active_subscriptions"],
                }).encode(),
            )
        if req.get_method() == "GET" and req.full_url.endswith("/sessions/v2-legacy"):
            return _FakeHttpResponse(200, json.dumps({"session_id": "v2-legacy", "status": "idle"}).encode())
        if req.get_method() == "POST" and "/stop?" in req.full_url:
            raise urllib.error.HTTPError(
                req.full_url,
                409,
                "Conflict",
                hdrs={},  # type: ignore[arg-type]
                fp=io.BytesIO(json.dumps({"detail": "session busy: schedule:7"}).encode()),
            )
        raise AssertionError(f"unexpected request {req.get_method()} {req.full_url}")

    client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=fake_opener,
    )
    st = client.get_session_status("v2-s1")
    assert st is not None
    assert st.state == "idle"
    assert st.quiescent is False
    assert st.is_quiescent_for_suspend is False
    assert st.active_background_tasks == ("bg-1",)
    assert st.active_background_shells == ("sh-1",)
    assert st.active_schedules == ("7",)
    assert st.active_subscriptions == ("sub-1",)

    legacy = client.get_session_status("v2-legacy")
    assert legacy is not None
    assert legacy.quiescent is None
    assert legacy.is_quiescent_for_suspend is True

    with pytest.raises(BridgeSessionBusyError):
        client.park_session("v2-s1", dedup_key="park-1", if_quiescent=True)
    assert recorded[-1] == (
        "POST",
        "http://127.0.0.1:45865/api/v1/sessions/v2-s1/stop?force=false&reap_host=true&if_quiescent=true",
    )


def test_http_client_skips_conditional_park_against_older_bridge_without_quiescent_stop() -> None:
    """Mixed-version safety: Dispatch refuses conditional park when Bridge lacks quiescent_stop."""
    recorded: list[tuple[str, str]] = []

    def older_bridge_opener(req: Any, timeout: float) -> _FakeHttpResponse:
        recorded.append((req.get_method(), req.full_url))
        if req.get_method() == "GET" and req.full_url.endswith("/health"):
            return _FakeHttpResponse(200, json.dumps({"capabilities": {"durable_managed_messages": 1}}).encode())
        raise AssertionError(f"must not issue stop on older Bridge: {req.get_method()} {req.full_url}")

    client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:45865", token="tok", http_opener=older_bridge_opener,
    )
    with pytest.raises(BridgeSessionBusyError, match="quiescent_stop"):
        client.park_session("v2-s1", dedup_key="park-old", if_quiescent=True)
    assert recorded == [("GET", "http://127.0.0.1:45865/health")]


def test_http_client_revalidates_quiescent_stop_after_404_endpoint_rediscovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a 404 endpoint flip to an older Bridge, conditional park must re-check /health and refuse."""
    from agent_dispatch.core_v2 import bridge_adapter

    cfg_dir = tmp_path / "bridge-cfg"
    cfg_dir.mkdir()
    (cfg_dir / "auth.yaml").write_text("token: tok\n", encoding="utf-8")
    urls = ["http://127.0.0.1:45001", "http://127.0.0.1:45002"]
    idx = [0]

    def fake_discover(_dir: Path, **_kw: Any) -> tuple[str, str]:
        url = urls[min(idx[0], len(urls) - 1)]
        idx[0] += 1
        return url, "tok"

    monkeypatch.setattr(bridge_adapter, "_discover_bridge_connection", fake_discover)
    recorded: list[tuple[str, str]] = []

    def opener(req: Any, timeout: float) -> _FakeHttpResponse:
        recorded.append((req.get_method(), req.full_url))
        if req.full_url == "http://127.0.0.1:45001/health":
            return _FakeHttpResponse(200, json.dumps({"capabilities": {"quiescent_stop": 1}}).encode())
        if req.full_url.startswith("http://127.0.0.1:45001/api/v1/sessions/v2-s1/stop?"):
            raise urllib.error.HTTPError(
                req.full_url, 404, "Not Found", hdrs={}, fp=io.BytesIO(b'{"detail":"not found"}'),  # type: ignore[arg-type]
            )
        if req.full_url == "http://127.0.0.1:45002/health":
            return _FakeHttpResponse(200, json.dumps({"capabilities": {"durable_managed_messages": 1}}).encode())
        raise AssertionError(f"must not POST stop to older rediscovered Bridge: {req.get_method()} {req.full_url}")

    client = HttpKeyedBridgeClient(config_dir=cfg_dir, http_opener=opener, cutover_settle_s=0.0)
    with pytest.raises(BridgeSessionBusyError, match="quiescent_stop"):
        client.park_session("v2-s1", dedup_key="park-flip", if_quiescent=True)
    assert recorded == [
        ("GET", "http://127.0.0.1:45001/health"),
        ("POST", "http://127.0.0.1:45001/api/v1/sessions/v2-s1/stop?force=false&reap_host=true&if_quiescent=true"),
        ("GET", "http://127.0.0.1:45002/health"),
    ]


def test_http_client_pins_post_stop_to_the_connection_verified_by_health(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A route flip between /health and POST /stop must still send POST /stop to the verified connection."""
    from agent_dispatch.core_v2 import bridge_adapter

    cfg_dir = tmp_path / "bridge-pin"
    cfg_dir.mkdir()
    (cfg_dir / "auth.yaml").write_text("token: tok\n", encoding="utf-8")
    (cfg_dir / "active.json").write_text('{"port": 45001}\n', encoding="utf-8")
    urls = ["http://127.0.0.1:45001", "http://127.0.0.1:45002"]
    idx = [0]

    def fake_discover(_dir: Path, **_kw: Any) -> tuple[str, str]:
        url = urls[min(idx[0], len(urls) - 1)]
        idx[0] += 1
        return url, "tok"

    monkeypatch.setattr(bridge_adapter, "_discover_bridge_connection", fake_discover)
    recorded: list[tuple[str, str]] = []

    def opener(req: Any, timeout: float) -> _FakeHttpResponse:
        recorded.append((req.get_method(), req.full_url))
        if req.full_url == "http://127.0.0.1:45001/health":
            # Simulate active.json mutating immediately after /health succeeds!
            (cfg_dir / "active.json").write_text('{"port": 45002, "flipped": true}\n', encoding="utf-8")
            return _FakeHttpResponse(200, json.dumps({"capabilities": {"quiescent_stop": 1}}).encode())
        if req.full_url == "http://127.0.0.1:45001/api/v1/sessions/v2-s1/stop?force=false&reap_host=true&if_quiescent=true":
            return _FakeHttpResponse(204, b"")
        raise AssertionError(f"POST escaped pinned verified connection: {req.get_method()} {req.full_url}")

    client = HttpKeyedBridgeClient(config_dir=cfg_dir, http_opener=opener, discovery_ttl_s=0.0)
    client.park_session("v2-s1", dedup_key="park-pin", if_quiescent=True)
    assert recorded == [
        ("GET", "http://127.0.0.1:45001/health"),
        ("POST", "http://127.0.0.1:45001/api/v1/sessions/v2-s1/stop?force=false&reap_host=true&if_quiescent=true"),
    ]


@pytest.mark.parametrize(
    ("label", "status_kwargs"),
    [
        ("reattach_pending", {"reattach_pending": True, "quiescent": False, "busy_reasons": ("reattach_pending",)}),
        ("background_subagent", {"quiescent": False, "active_background_tasks": ("agent-1",), "busy_reasons": ("background_tasks",)}),
        ("background_shell", {"quiescent": False, "active_background_shells": ("shell-1",), "busy_reasons": ("background_shells",)}),
        ("native_schedule", {"quiescent": False, "active_schedules": ("7",), "busy_reasons": ("active_schedules",)}),
        ("status_subscription", {"quiescent": False, "active_subscriptions": ("sub-1",), "busy_reasons": ("active_subscriptions",)}),
        ("adopted_turn", {"quiescent": False, "busy_reasons": ("adopted_turn",)}),
    ],
)
def test_supervisor_refuses_auto_suspend_when_turn_idle_session_is_not_quiescent(
    tmp_path: Path,
    label: str,
    status_kwargs: dict[str, Any],
) -> None:
    store = TaskStoreV2(tmp_path / f"{label}.db")
    bridge = _QuiescenceFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="pr-reviewer",
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
    )
    task = store.create_task(repo="org/repo", prompt="Review PR", target="pr-reviewer", now=100.0).task
    r1 = sup.run_cycle(now=100.0)
    assert r1.dispatched == [task.id]
    att = store.active_attachment(task.id)
    assert att is not None
    sid = att.bridge_session_id

    # Session is turn-idle ("idle") BUT holds an active async obligation -> MUST NOT suspend/park.
    bridge.statuses[sid] = BridgeSessionStatus(
        session_id=sid, state="idle", pending_queue_count=0, **status_kwargs,
    )
    r2 = sup.run_cycle(now=120.0)
    assert r2.auto_suspended == []
    assert bridge.park_calls == []
    cur = store.get_task(task.id)
    assert cur is not None and cur.status is TaskStatusV2.STARTED

    # Once genuinely quiescent, auto-suspend + conditional park proceed cleanly.
    bridge.statuses[sid] = BridgeSessionStatus(
        session_id=sid, state="idle", pending_queue_count=0, quiescent=True,
    )
    r3 = sup.run_cycle(now=140.0)
    assert r3.auto_suspended == [task.id]
    assert r3.parked_sessions == [task.id]
    assert bridge.park_calls == [(sid, True)]
    cur2 = store.get_task(task.id)
    assert cur2 is not None and cur2.status is TaskStatusV2.SUSPENDED


def test_supervisor_restores_started_when_conditional_park_returns_409_busy(
    tmp_path: Path,
) -> None:
    """Reproduces the TOCTOU race where session becomes busy between GET and conditional POST /stop."""
    store = TaskStoreV2(tmp_path / "toctou.db")
    bridge = _QuiescenceFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="pr-reviewer",
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
    )
    task = store.create_task(repo="org/repo", prompt="Review PR", target="pr-reviewer", now=100.0).task
    sup.run_cycle(now=100.0)
    att = store.active_attachment(task.id)
    assert att is not None
    sid = att.bridge_session_id

    # GET sees quiescent idle, but Bridge refuses conditional park with 409 Busy!
    bridge.statuses[sid] = BridgeSessionStatus(
        session_id=sid, state="idle", pending_queue_count=0, quiescent=True,
    )
    bridge.park_raises_busy = True
    r = sup.run_cycle(now=120.0)
    assert r.auto_suspended == []
    assert r.parked_sessions == []
    assert bridge.park_calls == [(sid, True)]
    cur = store.get_task(task.id)
    assert cur is not None and cur.status is TaskStatusV2.STARTED


def test_suspended_idle_turn_task_restores_to_started_if_session_is_non_quiescent(
    tmp_path: Path,
) -> None:
    store = TaskStoreV2(tmp_path / "restore.db")
    bridge = _QuiescenceFakeBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="pr-reviewer",
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
    )
    task = store.create_task(repo="org/repo", prompt="Review PR", target="pr-reviewer", now=100.0).task
    sup.run_cycle(now=100.0)
    att = store.active_attachment(task.id)
    assert att is not None
    sid = att.bridge_session_id

    # Simulate an unparked idle_turn suspension whose session now holds an active schedule.
    store.suspend_task(task.id, "sup-1", reason="idle_turn", now=110.0)
    bridge.statuses[sid] = BridgeSessionStatus(
        session_id=sid,
        state="idle",
        pending_queue_count=0,
        quiescent=False,
        active_schedules=("7",),
        busy_reasons=("active_schedules",),
    )
    r = sup.run_cycle(now=130.0)
    assert r.parked_sessions == []
    assert bridge.park_calls == []
    cur = store.get_task(task.id)
    assert cur is not None and cur.status is TaskStatusV2.STARTED


def test_supervisor_rejects_conditional_park_when_adapter_lacks_if_quiescent(
    tmp_path: Path,
) -> None:
    """Legacy/injected adapter lacking if_quiescent must refuse conditional parking instead of dropping the guard."""

    class _LegacyAdapterBridge(_QuiescenceFakeBridge):
        def park_session(self, bridge_session_id: str, *, dedup_key: str) -> None:  # type: ignore[override]
            self.park_calls.append((bridge_session_id, False))

    store = TaskStoreV2(tmp_path / "legacy_adapter.db")
    bridge = _LegacyAdapterBridge()
    sup = SupervisorV2(
        store=store,
        bridge=bridge,
        supervisor_id="sup-1",
        repo="org/repo",
        target="pr-reviewer",
        auto_suspend_on_idle=True,
        idle_suspend_grace_seconds=0.0,
    )
    task = store.create_task(repo="org/repo", prompt="Review PR", target="pr-reviewer", now=100.0).task
    sup.run_cycle(now=100.0)
    att = store.active_attachment(task.id)
    assert att is not None
    sid = att.bridge_session_id

    bridge.statuses[sid] = BridgeSessionStatus(
        session_id=sid, state="idle", pending_queue_count=0, quiescent=True,
    )
    r = sup.run_cycle(now=120.0)
    assert r.auto_suspended == []
    assert r.parked_sessions == []
    assert bridge.park_calls == []
    cur = store.get_task(task.id)
    assert cur is not None and cur.status is TaskStatusV2.STARTED
