"""Tests for model and reasoning-effort propagation across V1 and V2 resume paths."""

from __future__ import annotations

from email.message import Message
import io
import json
import subprocess
from typing import Any
import urllib.error
import urllib.request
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

    def fake_resume_worker(sid: str, prompt: str, **kwargs: Any) -> bool:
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

    def fake_run_bg(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        del timeout
        if "resume" in argv:
            order.append(f"resume:{' '.join(argv)}")
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"session_id": "s1", "status": "idle", "client_running": True}),
                stderr="",
            )
        if "--managed-message-receipt" in argv:
            order.append("receipt_probe")
            return subprocess.CompletedProcess(
                argv, 4,
                stdout=json.dumps({"found": False, "session_id": "s1", "idempotency_key": "idem-1"}),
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

    def fake_run_startup(
        argv: list[str], *, input_text: str, policy: StartupTimeouts,
    ) -> subprocess.CompletedProcess[str]:
        del input_text, policy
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
    assert order[0] == "receipt_probe"
    assert order[1].startswith("resume:")
    assert "--model gpt-6.2-sol --effort high" in order[1]
    assert order[2] == "send"


def test_resume_worker_keyed_refuses_send_when_override_resume_ambiguous_or_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent = False

    def fake_run_startup(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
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

    def fake_strict_resume(
        _exe: list[str], sid: str, *, timeout: float,
        model: str | None = None, effort: str | None = None,
    ) -> str:
        del timeout
        calls.append(f"resume:{sid}:{model}:{effort}")
        return "refused"

    def fake_run_startup(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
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
    def __init__(self, status: int, payload: dict[str, object]) -> None:
        self.status = status
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        return None

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


def test_v2_resume_session_fails_closed_on_old_bridge_without_resume_preferences() -> None:
    seen: list[tuple[str, str, dict[str, object] | None]] = []

    def opener(req: urllib.request.Request, _timeout: float) -> _FakeHTTPResponse:
        raw = req.data if isinstance(req.data, (bytes, bytearray)) else None
        body = json.loads(raw.decode("utf-8")) if raw else None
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


def test_v2_resume_session_sends_model_effort_and_rejects_409_and_disables_health_conn_refresh() -> None:
    seen: list[tuple[str, str, dict[str, object] | None]] = []

    def opener(req: urllib.request.Request, _timeout: float) -> _FakeHTTPResponse:
        raw = req.data if isinstance(req.data, (bytes, bytearray)) else None
        body = json.loads(raw.decode("utf-8")) if raw else None
        seen.append((req.get_method(), req.full_url, body))
        if req.full_url.endswith("/health"):
            return _FakeHTTPResponse(200, {"capabilities": {"resume_preferences": 1}})
        if req.full_url.endswith("/sessions/s1/resume"):
            return _FakeHTTPResponse(200, {"session_id": "s1", "status": "idle"})
        if req.full_url.endswith("/sessions/s2/resume"):
            raise urllib.error.HTTPError(
                req.full_url, 409, "Conflict", hdrs=Message(),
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

    with pytest.raises(BridgeAdapterError, match="409"):
        adapter.resume_session("s2", allow_already_active=True)


def test_v2_pinned_health_check_never_silently_switches_connection_on_transport_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    adapter = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:9999", token="t",
        model="gpt-6.2-sol", effort="high",
    )

    def spy_request(method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        calls.append({"method": method, "path": path, **kwargs})
        if path == "/health":
            return 200, {"capabilities": {"resume_preferences": 1}}
        return 200, {"session_id": "s1", "status": "idle"}

    monkeypatch.setattr(adapter, "_request_json", spy_request)
    adapter.resume_session("s1")
    assert calls[0]["path"] == "/health"
    assert calls[0]["retry_on_conn_refresh"] is False
    assert calls[1]["path"] == "/api/v1/sessions/s1/resume"
    assert calls[1]["retry_on_conn_refresh"] is False
    assert calls[0]["pinned_conn"].base_url == calls[1]["pinned_conn"].base_url


def test_v2_supervisor_defers_running_session_when_model_override_configured() -> None:
    class _DummySup(_SupervisorRoundsMixin):
        def __init__(self) -> None:
            self._bridge = MagicMock()
            self._bridge._model = "gpt-6.2-sol"
            self._bridge._effort = "high"
            self._bridge.resume_session = MagicMock(return_value=BridgeSessionRef(session_id="s1"))

    sup = _DummySup()
    with pytest.raises(BridgeSessionResumePendingError, match="deferring send until idle"):
        sup._ensure_live_transport_for_delivery("s1", "running")
    with pytest.raises(BridgeSessionResumePendingError, match="deferring send until idle"):
        sup._ensure_live_transport_for_delivery("s1", "stopping")
    sup._bridge.resume_session.assert_not_called()

    assert sup._ensure_live_transport_for_delivery("s1", "idle") == "s1"
    sup._bridge.resume_session.assert_called_once()


def test_v2_resume_defers_transient_busy_or_stopping_409_and_keeps_unsupported_fatal() -> None:
    def opener(req: urllib.request.Request, _timeout: float) -> _FakeHTTPResponse:
        if req.full_url.endswith("/health"):
            return _FakeHTTPResponse(200, {"capabilities": {"resume_preferences": 1}})
        if req.full_url.endswith("/sessions/busy/resume"):
            raise urllib.error.HTTPError(
                req.full_url, 409, "Conflict", hdrs=Message(),
                fp=io.BytesIO(json.dumps({
                    "detail": "Session busy is busy or not quiescent idle (background_tasks); retry resume with preference override once idle",
                }).encode()),
            )
        if req.full_url.endswith("/sessions/stopping/resume"):
            raise urllib.error.HTTPError(
                req.full_url, 409, "Conflict", hdrs=Message(),
                fp=io.BytesIO(json.dumps({
                    "detail": "Session stopping is stopping; retry resume with preference override after stop settles",
                }).encode()),
            )
        if req.full_url.endswith("/sessions/badmodel/resume"):
            raise urllib.error.HTTPError(
                req.full_url, 409, "Conflict", hdrs=Message(),
                fp=io.BytesIO(json.dumps({
                    "detail": "resume preference override not verified: model=bad (not-offered)",
                }).encode()),
            )
        raise AssertionError(req.full_url)

    adapter = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:9999", token="t",
        model="gpt-6.2-sol", effort="high",
        http_opener=opener,
    )
    with pytest.raises(BridgeSessionResumePendingError, match="busy or not quiescent"):
        adapter.resume_session("busy", allow_already_active=True)
    with pytest.raises(BridgeSessionResumePendingError, match="is stopping"):
        adapter.resume_session("stopping", allow_already_active=True)
    with pytest.raises(BridgeAdapterError, match="not-offered"):
        adapter.resume_session("badmodel", allow_already_active=True)


def test_v1_resume_worker_keyed_reconciles_existing_receipt_before_idle_preference_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil.startup import StartupTimeouts
    from agent_dispatch import bridge_continuation_cli as cli

    seen_cmds: list[list[str]] = []
    good_digest = cli._managed_message_request_digest("follow-up prompt", caller_id="agent-dispatch")

    def fake_capture(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
        del timeout
        seen_cmds.append(list(argv))
        if "--managed-message-receipt" in argv:
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({
                    "found": True,
                    "session_id": "s1",
                    "idempotency_key": "k-1",
                    "delivery_state": "handoff_committed",
                    "duplicate": True,
                    "request_digest": good_digest,
                }),
                stderr="",
            )
        if "status" in argv:
            return subprocess.CompletedProcess(
                argv, 0,
                stdout=json.dumps({"session_id": "s1", "status": "running", "client_running": True}),
                stderr="",
            )
        raise AssertionError(f"unexpected capture command: {argv}")

    def fail_startup(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise AssertionError("must not resend prompt when existing receipt is already reconciled")

    monkeypatch.setattr("agent_dispatch.procutil.run_background_capture", fake_capture)
    ok = cli.resume_worker_keyed(
        ["agent-bridge"],
        "s1",
        "follow-up prompt",
        idempotency_key="k-1",
        policy=StartupTimeouts(communication=10.0, process=30.0),
        run_startup_fn=fail_startup,
        unavailable_exc=RuntimeError,
        model="gpt-6.2-sol",
        effort="high",
    )
    assert ok is True
    assert any("--managed-message-receipt" in cmd for cmd in seen_cmds)
    assert not any("resume" in cmd for cmd in seen_cmds)

    # Reusing the same key with a DIFFERENT prompt MUST fail with payload-digest conflict.
    with pytest.raises(RuntimeError, match="managed_message_key_conflict"):
        cli.resume_worker_keyed(
            ["agent-bridge"],
            "s1",
            "DIFFERENT prompt payload",
            idempotency_key="k-1",
            policy=StartupTimeouts(communication=10.0, process=30.0),
            run_startup_fn=fail_startup,
            unavailable_exc=RuntimeError,
            model="gpt-6.2-sol",
            effort="high",
        )


def test_v2_receipt_lookup_disables_cutover_settlement_validates_digest_and_restores_idle_liveness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    adapter = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:9999", token="t",
        model="gpt-6.2-sol", effort="high",
    )

    def spy_request(method: str, path: str, **kwargs: Any) -> tuple[int, Any]:
        calls.append({"method": method, "path": path, **kwargs})
        if "idempotency_key=missing" in path:
            return 404, {"detail": {"code": "managed_message_receipt_missing"}}
        if "idempotency_key=conflict" in path:
            return 409, {"detail": {"code": "managed_message_key_conflict"}}
        digest = adapter._managed_message_request_digest("hello", caller_id="c1")
        return 200, {
            "session_id": "s1",
            "idempotency_key": "ok-1",
            "delivery_state": "queued",
            "request_digest": digest,
        }

    monkeypatch.setattr(adapter, "_request_json", spy_request)
    assert adapter.get_managed_message_receipt("s1", idempotency_key="missing", prompt="hello", caller_id="c1") is None
    assert calls[-1]["settle_404_on_discovered"] is False

    with pytest.raises(BridgeAdapterError, match="409"):
        adapter.get_managed_message_receipt("s1", idempotency_key="conflict", prompt="different", caller_id="c1")

    rec = adapter.get_managed_message_receipt("s1", idempotency_key="ok-1", prompt="hello", caller_id="c1")
    assert rec is not None and rec["delivery_state"] == "queued"

    # Idle recipient during queued receipt recovery MUST verify/restore liveness without resending.
    class _DummySup(_SupervisorRoundsMixin):
        def __init__(self) -> None:
            self._bridge = MagicMock()
            self._bridge._model = "gpt-6.2-sol"
            self._bridge._effort = "high"
            self._bridge.get_managed_message_receipt = MagicMock(return_value=rec)
            self._bridge.resume_session = MagicMock(return_value=BridgeSessionRef(session_id="s1", state="idle"))
            self._bridge.submit_prompt = MagicMock(side_effect=AssertionError("must not resend"))

    sup = _DummySup()
    eff_sid, ret_sid = sup._deliver_with_receipt_reconciliation(
        "s1", "idle", "hello", delivery_key="ok-1", caller_id="c1",
    )
    assert (eff_sid, ret_sid) == ("s1", "s1")
    sup._bridge.resume_session.assert_called_once()
    sup._bridge.submit_prompt.assert_not_called()
