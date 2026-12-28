"""Tests for model and reasoning-effort propagation across V1 and V2 resume paths."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import MagicMock

import pytest

from agent_dispatch import bridge
from agent_dispatch.bridge_continuation_cli import (
    resume_worker_keyed,
    strict_resume_arguments,
)
from agent_dispatch.core_v2.bridge_adapter import HttpKeyedBridgeClient
from agent_dispatch.core_v2.models import (
    BridgeAdapterError,
    BridgeSessionResumePendingError,
)
from agent_dispatch.core_v2.supervisor import BridgeSessionRef
from agent_dispatch.core_v2.supervisor_rounds import _SupervisorRoundsMixin
from agent_dispatch.spawn_factories import _default_local_resume, make_local_resume
from agent_procutil.startup import StartupTimeouts


# -- V1 CLI & continuation tests ---------------------------------------------


def test_strict_resume_arguments_include_model_and_effort_when_provided() -> None:
    assert strict_resume_arguments("s1") == [
        "--json", "resume", "s1", "--require-agent-hosting", "--strict",
    ]
    assert strict_resume_arguments("s1", model="gpt-6.2-sol", effort="high") == [
        "--json", "resume", "s1", "--require-agent-hosting", "--strict",
        "--model", "gpt-6.2-sol", "--effort", "high",
    ]


def test_make_local_resume_returns_default_when_unconfigured_and_forwards_when_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert make_local_resume() is _default_local_resume
    captured: list[dict[str, object]] = []

    def fake_resume_worker(sid, prompt, **kwargs):
        captured.append({"sid": sid, "prompt": prompt, **kwargs})
        return True

    monkeypatch.setattr(bridge, "resume_worker", fake_resume_worker)
    fn = make_local_resume(model="gpt-6.2-sol", reasoning_effort="high")
    assert fn("s-99", "continue", idempotency_key="k1") is True
    assert captured == [{
        "sid": "s-99",
        "prompt": "continue",
        "idempotency_key": "k1",
        "model": "gpt-6.2-sol",
        "reasoning_effort": "high",
    }]


def test_resume_worker_keyed_verifies_model_effort_before_first_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []

    def fake_run_bg(argv, *, timeout):
        if "resume" in argv:
            order.append(f"resume:{' '.join(argv)}")
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"session_id": "s1", "status": "idle", "client_running": True}),
                stderr="",
            )
        if "show" in argv or "status" in argv:
            order.append("probe")
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"session_id": "s1", "status": "idle", "client_running": True}),
                stderr="",
            )
        raise AssertionError(f"unexpected bg call: {argv}")

    def fake_run_startup(argv, *, input_text, policy):
        order.append("send")
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "accepted": True,
                "idempotency_key": "idem-1",
                "outcome": "queued",
                "delivery_state": "queued",
            }),
            stderr="",
        )

    monkeypatch.setattr("agent_dispatch.procutil.run_background_capture", fake_run_bg)
    monkeypatch.setattr(
        "agent_dispatch.bridge_continuation_cli._probe_session_status",
        lambda _exe, _sid, *, timeout: {"session_id": "s1", "status": "idle", "client_running": True},
    )

    ok = resume_worker_keyed(
        ["agent-bridge"], "s1", "hello",
        idempotency_key="idem-1",
        policy=StartupTimeouts(communication=10.0, process=30.0),
        run_startup_fn=fake_run_startup,
        unavailable_exc=bridge.BridgeUnavailable,
        model="gpt-6.2-sol",
        effort="high",
    )
    assert ok is True
    assert order[0].startswith("resume:")
    assert "--model gpt-6.2-sol --effort high" in order[0]
    assert order[1] == "send"


def test_resume_worker_keyed_refuses_send_when_override_resume_ambiguous_or_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = False

    def fake_run_startup(*_args, **_kwargs):
        nonlocal sent
        sent = True
        raise AssertionError("send must not run when preference resume fails")

    for outcome in ("refused", "ambiguous"):
        monkeypatch.setattr(
            "agent_dispatch.bridge_continuation_cli.strict_resume_dormant_session",
            lambda *_a, _o=outcome, **_kw: _o,
        )
        with pytest.raises(bridge.BridgeUnavailable, match=outcome):
            resume_worker_keyed(
                ["agent-bridge"], "s1", "hello",
                idempotency_key="idem-1",
                policy=StartupTimeouts(communication=10.0, process=30.0),
                run_startup_fn=fake_run_startup,
                unavailable_exc=bridge.BridgeUnavailable,
                model="gpt-6.2-sol",
                effort="high",
            )
    assert sent is False


def test_unkeyed_resume_worker_verifies_override_before_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(bridge, "_agent_bridge_launch_prefix", lambda: ["agent-bridge"])

    def fake_strict_resume(_exe, sid, *, timeout, model=None, effort=None):
        calls.append(f"resume:{sid}:{model}:{effort}")
        return "refused"

    def fake_run_startup(*_args, **_kwargs):
        calls.append("send")
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(
        "agent_dispatch.bridge_continuation_cli.strict_resume_dormant_session",
        fake_strict_resume,
    )
    monkeypatch.setattr(bridge, "run_startup", fake_run_startup)

    with pytest.raises(bridge.BridgeUnavailable, match="refused"):
        bridge.resume_worker("s1", "go", model="gpt-6.2-sol", reasoning_effort="high")
    assert calls == ["resume:s1:gpt-6.2-sol:high"]


# -- V2 HttpKeyedBridgeClient & SupervisorV2 tests ---------------------------


class _FakeHTTPResponse:
    def __init__(self, status: int, payload: dict[str, object]):
        self.status = status
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_v2_resume_session_fails_closed_on_old_bridge_without_resume_preferences() -> None:
    seen: list[tuple[str, str, dict[str, object] | None]] = []

    def opener(req, _timeout):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        seen.append((req.get_method(), req.full_url, body))
        if req.full_url.endswith("/health"):
            return _FakeHTTPResponse(200, {"capabilities": {"durable_managed_messages": 1}})
        raise AssertionError("must not POST /resume to old bridge without resume_preferences")

    adapter = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:9999", token="t",
        model="gpt-6.2-sol", effort="high",
        http_opener=opener,
    )
    with pytest.raises(BridgeAdapterError, match="resume_preferences"):
        adapter.resume_session("s1", allow_already_active=True)
    assert len(seen) == 1 and seen[0][1].endswith("/health")


def test_v2_resume_session_sends_model_effort_and_rejects_409_when_override_configured() -> None:
    import urllib.error
    import io

    seen: list[tuple[str, str, dict[str, object] | None]] = []

    def opener(req, _timeout):
        body = json.loads(req.data.decode("utf-8")) if req.data else None
        seen.append((req.get_method(), req.full_url, body))
        if req.full_url.endswith("/health"):
            return _FakeHTTPResponse(200, {"capabilities": {"resume_preferences": 1}})
        if req.full_url.endswith("/sessions/s1/resume"):
            return _FakeHTTPResponse(200, {"session_id": "s1", "status": "idle"})
        if req.full_url.endswith("/sessions/s2/resume"):
            raise urllib.error.HTTPError(
                req.full_url, 409, "Conflict", hdrs=None,
                fp=io.BytesIO(json.dumps({"detail": "Session s2 is idle, not stopped"}).encode()),
            )
        raise AssertionError(req.full_url)

    adapter = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:9999", token="t",
        model="gpt-6.2-sol", effort="high",
        http_opener=opener,
    )
    ref = adapter.resume_session("s1", allow_already_active=True)
    assert ref.session_id == "s1"
    assert seen[-1] == ("POST", "http://127.0.0.1:9999/api/v1/sessions/s1/resume", {"model": "gpt-6.2-sol", "effort": "high"})

    # Unlike no-override probes, 409 is NOT silently treated as success when override is configured.
    with pytest.raises(BridgeAdapterError, match="409"):
        adapter.resume_session("s2", allow_already_active=True)


def test_v2_supervisor_defers_running_session_when_model_override_configured() -> None:
    class _DummySup(_SupervisorRoundsMixin):
        def __init__(self):
            self._bridge = MagicMock()
            self._bridge._model = "gpt-6.2-sol"
            self._bridge._effort = "high"
            self._bridge.resume_session = MagicMock(return_value=BridgeSessionRef(session_id="s1"))

    sup = _DummySup()
    with pytest.raises(BridgeSessionResumePendingError, match="deferring send until idle"):
        sup._ensure_live_transport_for_delivery("s1", "running")
    sup._bridge.resume_session.assert_not_called()

    # Idle session invokes resume_session to verify/apply overrides before delivery.
    assert sup._ensure_live_transport_for_delivery("s1", "idle") == "s1"
    sup._bridge.resume_session.assert_called_once()
