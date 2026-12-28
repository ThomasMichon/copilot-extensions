"""Tests for explicit ``--model`` and ``--effort`` overrides on ``agent-bridge resume``."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from agent_remote_driver.session_preferences import PreferenceApplicationError

from agent_bridge.acp_client import AcpClient
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.models import ResumeSessionRequest, SessionStatus
from agent_bridge.resume_preferences import (
    CAPABILITY,
    CAPABILITY_VERSION,
    apply_live_session_preferences,
    apply_verified_resume_preferences,
    normalize_resume_preferences,
    persist_session_overrides,
)
from agent_bridge.session_lifecycle_cli import _cmd_resume


def _option(opt_id: str, current: str, values: list[str]) -> dict[str, object]:
    return {
        "id": opt_id,
        "currentValue": current,
        "options": [{"value": v} for v in values],
    }


class _FakeConnection:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, str, str]] = []

    async def set_config_option(self, *, config_id: str, session_id: str, value: str):
        self.calls.append((config_id, session_id, value))
        return self._handler(config_id, session_id, value)


def _make_client(
    *,
    preference_source: str = "caller-settings",
    confirmed: dict[str, str] | None = None,
    resume_preferences: dict[str, str] | None = None,
    handler=None,
) -> tuple[AcpClient, list[tuple[str, dict[str, object]]], _FakeConnection]:
    events: list[tuple[str, dict[str, object]]] = []
    client = AcpClient(
        on_event=lambda name, data: events.append((name, data)),
        preference_source=preference_source,
        confirmed_preferences=confirmed,
        resume_preferences=resume_preferences,
    )
    conn = _FakeConnection(handler or (lambda *_args: SimpleNamespace(config_options=[])))
    client._connection = conn  # type: ignore[assignment]
    client._acp_session_id = "acp-sess-1"
    return client, events, conn


# -- Schema validation -------------------------------------------------------


def test_resume_request_schema_validates_model_effort_and_conflicts() -> None:
    req = ResumeSessionRequest(model="  gpt-6.2-sol ", effort=" high ")
    assert req.model == "gpt-6.2-sol"
    assert req.effort == "high"

    empty = ResumeSessionRequest()
    assert empty.model is None and empty.effort is None

    with pytest.raises(ValidationError):
        ResumeSessionRequest(model="   ")
    with pytest.raises(ValidationError):
        ResumeSessionRequest(effort="high\n")
    with pytest.raises(ValidationError):
        ResumeSessionRequest(unknown_field="x")  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="Retained recovery cannot override"):
        ResumeSessionRequest(
            model="gpt-6.2-sol",
            retained_recovery={
                "version": 1,
                "operation_id": "op-1",
                "journal_key": "a" * 64,
                "native_session_id": "native-1",
                "head_revision": 1,
                "bridge_installation": "/bridge",
            },
        )


def test_normalize_resume_preferences_maps_keys() -> None:
    assert normalize_resume_preferences(None, None) == {}
    assert normalize_resume_preferences("gpt-6.2-sol", "high") == {
        "model": "gpt-6.2-sol",
        "reasoning_effort": "high",
    }
    with pytest.raises(ValueError, match="non-empty"):
        normalize_resume_preferences("  ", None)


# -- ACP application, ordering, verification, rollback, and #15772 parity ---


@pytest.mark.asyncio
async def test_apply_verified_resume_preferences_model_first_then_effort_and_preserves_context() -> None:
    state = {"model": "gemini-4-neon", "reasoning_effort": "medium", "context": "long_context"}

    def handler(config_id: str, _sid: str, value: str):
        state[config_id] = value
        # New model expands offered efforts to include xhigh/high.
        efforts = ["low", "medium", "high"] if state["model"] == "gpt-6.2-sol" else ["medium"]
        return SimpleNamespace(config_options=[
            _option("model", state["model"], ["gemini-4-neon", "gpt-6.2-sol"]),
            _option("reasoning_effort", state["reasoning_effort"], efforts),
            _option("context", state["context"], ["default", "long_context"]),
        ])

    client, events, conn = _make_client(
        preference_source="caller-settings",
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "medium", "context": "long_context"},
        resume_preferences={"model": "gpt-6.2-sol", "reasoning_effort": "high"},
        handler=handler,
    )
    initial_options = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "medium", ["medium"]),
        _option("context", "long_context", ["default", "long_context"]),
    ]

    await client._apply_model_config(initial_options, resuming=True)

    assert [c[0] for c in conn.calls] == ["model", "reasoning_effort"]
    assert client.confirmed_preferences == {
        "model": "gpt-6.2-sol",
        "reasoning_effort": "high",
        "context": "long_context",
    }
    event_names = [e[0] for e in events]
    assert "usage_update" in event_names
    assert ("usage_update", {"model": "gpt-6.2-sol"}) in events
    assert ("model_applied", {"model": "gpt-6.2-sol", "reasoning_effort": "high"}) in events
    assert any(name == "preference_selected" and data["model"] == "gpt-6.2-sol" for name, data in events)


@pytest.mark.asyncio
async def test_no_override_resume_preserves_15772_confirmed_preferences() -> None:
    calls: list[tuple[str, str, str]] = []

    def handler(config_id: str, sid: str, value: str):
        calls.append((config_id, sid, value))
        return SimpleNamespace(config_options=[
            _option("model", value, ["gemini-4-neon", "gpt-6.2-sol"]),
        ])

    client, _events, _conn = _make_client(
        preference_source="caller-settings",
        confirmed={"model": "gemini-4-neon"},
        resume_preferences=None,
        handler=handler,
    )
    client.model_override = "gpt-6.2-sol"  # Creation-time override must NOT clobber #15772 on plain resume
    options = [_option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"])]
    await client._apply_model_config(options, resuming=True)
    assert calls == []
    assert client.confirmed_preferences == {"model": "gemini-4-neon"}


@pytest.mark.asyncio
async def test_partial_apply_effort_failure_reverts_model_and_stages_no_success_events() -> None:
    state = {"model": "gemini-4-neon", "reasoning_effort": "medium"}

    def handler(config_id: str, _sid: str, value: str):
        if config_id == "model":
            state["model"] = value
            return SimpleNamespace(config_options=[
                _option("model", state["model"], ["gemini-4-neon", "gpt-6.2-sol"]),
                _option("reasoning_effort", state["reasoning_effort"], ["low", "medium"]),
            ])
        raise RuntimeError("boom")

    client, events, conn = _make_client(
        preference_source="target-settings",
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "medium"},
        handler=handler,
    )
    options = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "medium", ["low", "medium"]),
    ]

    with pytest.raises(PreferenceApplicationError, match="reasoning_effort=high"):
        await apply_verified_resume_preferences(
            client, options,
            requested={"model": "gpt-6.2-sol", "reasoning_effort": "high"},
            target_mode=True,
        )

    # Model was mutated to gpt-6.2-sol, effort was not-offered, so model reverted to gemini-4-neon.
    assert state["model"] == "gemini-4-neon"
    assert [c[:3:2] for c in conn.calls] == [("model", "gpt-6.2-sol"), ("model", "gemini-4-neon")]
    # Zero success events emitted on failure.
    assert not any(name in {"usage_update", "model_applied", "preference_selected"} for name, _ in events)
    assert client.confirmed_preferences == {"model": "gemini-4-neon", "reasoning_effort": "medium"}


@pytest.mark.asyncio
async def test_model_only_override_fails_if_preserved_effort_unavailable_on_new_model() -> None:
    state = {"model": "gemini-4-neon", "reasoning_effort": "xhigh"}

    def handler(config_id: str, _sid: str, value: str):
        state[config_id] = value
        efforts = ["low", "medium"] if state["model"] == "small-model" else ["medium", "xhigh"]
        eff_val = "medium" if state["model"] == "small-model" else "xhigh"
        return SimpleNamespace(config_options=[
            _option("model", state["model"], ["gemini-4-neon", "small-model"]),
            _option("reasoning_effort", eff_val, efforts),
        ])

    client, events, _conn = _make_client(
        preference_source="caller-settings",
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "xhigh"},
        handler=handler,
    )
    options = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "small-model"]),
        _option("reasoning_effort", "xhigh", ["medium", "xhigh"]),
    ]

    with pytest.raises(PreferenceApplicationError, match="reasoning_effort=xhigh"):
        await apply_verified_resume_preferences(
            client, options, requested={"model": "small-model"}, target_mode=False,
        )

    assert state["model"] == "gemini-4-neon"
    assert not any(name == "usage_update" for name, _ in events)


# -- Quiescent live idle switching & busy refusal ----------------------------


@pytest.mark.asyncio
async def test_apply_live_session_preferences_switches_quiescent_idle_and_refuses_busy() -> None:
    state = {"model": "gemini-4-neon", "reasoning_effort": "medium"}

    def handler(config_id: str, _sid: str, value: str):
        state[config_id] = value
        return SimpleNamespace(config_options=[
            _option("model", state["model"], ["gemini-4-neon", "gpt-6.2-sol"]),
            _option("reasoning_effort", state["reasoning_effort"], ["medium", "high"]),
        ])

    client, _events, _conn = _make_client(
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "medium"},
        handler=handler,
    )
    client._verified_options = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "medium", ["medium", "high"]),
    ]
    client._prompt_lock = asyncio.Lock()
    client._prompt_in_flight = False
    client._loading_session = False
    client._out_of_turn_open = False
    client._process = SimpleNamespace(returncode=None)  # type: ignore[assignment]

    session = SimpleNamespace(
        session_id="sess-idle",
        status=SessionStatus.IDLE,
        client=client,
        _prompt_task=None,
        model_override="gemini-4-neon",
        effort_override="medium",
    )

    effective = await apply_live_session_preferences(
        session,  # type: ignore[arg-type]
        {"model": "gpt-6.2-sol", "reasoning_effort": "high"},
    )
    assert effective["model"] == "gpt-6.2-sol"
    assert effective["reasoning_effort"] == "high"

    # Busy session must be refused without mutating state.
    client._prompt_in_flight = True
    with pytest.raises(ValueError, match="busy or not quiescent idle"):
        await apply_live_session_preferences(
            session,  # type: ignore[arg-type]
            {"model": "gemini-4-neon"},
        )


def test_persist_session_overrides_preserves_existing_config_json_keys() -> None:
    stored: dict[str, object] = {}

    class _FakeDB:
        def get_session(self, _sid: str):
            return {"config_json": json.dumps({"dispatch_origin": {"task_id": "t1"}, "mcp_servers": []})}

        def execute_write(self, _sql: str, params):
            stored["config_json"] = json.loads(params[0])

    session = SimpleNamespace(session_id="s1", model_override=None, effort_override=None)
    persist_session_overrides(_FakeDB(), session, model="gpt-6.2-sol", effort="high")  # type: ignore[arg-type]
    assert session.model_override == "gpt-6.2-sol"
    assert session.effort_override == "high"
    assert stored["config_json"] == {
        "dispatch_origin": {"task_id": "t1"},
        "mcp_servers": [],
        "model_override": "gpt-6.2-sol",
        "effort_override": "high",
    }


# -- Core v2 facade & client capability floor & CLI guardrails ---------------


@pytest.mark.asyncio
async def test_core_v2_facade_forwards_legacy_and_rejects_v2_resume_overrides() -> None:
    legacy = MagicMock()
    legacy.resume_session = AsyncMock(return_value="legacy-ok")
    facade = object.__new__(CoreV2SessionFacade)
    facade._legacy = legacy  # type: ignore[attr-defined]
    facade._resolve_v2_record = lambda sid: None if sid == "leg-1" else SimpleNamespace(session_id="v2-1")  # type: ignore[method-assign]

    res = await facade.resume_session("leg-1", model="gpt-6.2-sol", effort="high")
    assert res == "legacy-ok"
    assert legacy.resume_session.await_args.kwargs["model"] == "gpt-6.2-sol"
    assert legacy.resume_session.await_args.kwargs["effort"] == "high"

    with pytest.raises(ValueError, match="core_v2"):
        await facade.resume_session("v2-1", model="gpt-6.2-sol")


def test_client_resume_session_fails_closed_without_capability_and_sends_body_when_advertised() -> None:
    client = BridgeClient("http://127.0.0.1:1", token="tok")
    requests: list[tuple[str, str, object]] = []

    def fake_request(method: str, path: str, body=None, **_kwargs):
        requests.append((method, path, body))
        if path == "/health":
            return {"protocol_version": 99, "capabilities": {}}
        return {"session_id": "s1", "status": "idle"}

    client._request = fake_request  # type: ignore[method-assign]
    with pytest.raises(BridgeClientError, match=CAPABILITY):
        client.resume_session("s1", model="gpt-6.2-sol", effort="high")
    assert all(path != "/api/v1/sessions/s1/resume" for _, path, _ in requests)

    requests.clear()

    def fake_supported(method: str, path: str, body=None, **_kwargs):
        requests.append((method, path, body))
        if path == "/health":
            return {
                "protocol_version": 99,
                "capabilities": {
                    CAPABILITY: CAPABILITY_VERSION,
                    "retained_workspace_creation_writer_resume": 1,
                },
            }
        return {"session_id": "s1", "status": "idle"}

    client._request = fake_supported  # type: ignore[method-assign]
    res = client.resume_session("s1", model="gpt-6.2-sol", effort="high")
    assert res["status"] == "idle"
    post_calls = [b for m, p, b in requests if m == "POST" and p == "/api/v1/sessions/s1/resume"]
    assert post_calls == [{"model": "gpt-6.2-sol", "effort": "high"}]


def test_cli_resume_rejects_model_effort_with_incompatible_flags() -> None:
    args = SimpleNamespace(
        session_id="s1",
        worktree_id=None,
        bridge=False,
        legacy_selector=False,
        all_projects=False,
        machine=None,
        namespace=None,
        force=True,
        strict=True,
        cli=False,
        worktree_writer_file=None,
        retained_recovery_file=None,
        model="gpt-6.2-sol",
        effort="high",
    )
    with pytest.raises(SystemExit) as exc:
        _cmd_resume(args)  # type: ignore[arg-type]
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_http_resume_route_forwards_model_effort_and_maps_preference_failure_to_409() -> None:
    from fastapi import HTTPException
    from agent_bridge.routes.session_resume import resume_session as route_resume

    mgr = MagicMock()
    mgr.resume_session = AsyncMock(
        side_effect=PreferenceApplicationError("resume preference override not verified: model=bad (not-offered)")
    )
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_manager=mgr, ready=True)))
    body = ResumeSessionRequest(model="bad", effort="high")

    with pytest.raises(HTTPException) as exc:
        await route_resume("s1", req, body)  # type: ignore[arg-type]
    assert exc.value.status_code == 409
    assert "not-offered" in str(exc.value.detail)
    assert mgr.resume_session.await_args.kwargs == {"model": "bad", "effort": "high"}
