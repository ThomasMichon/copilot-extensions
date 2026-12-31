"""Tests for explicit ``--model`` and ``--effort`` overrides on ``agent-bridge resume``."""

from __future__ import annotations

from collections.abc import Callable
import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from agent_remote_driver.session_preferences import PreferenceApplicationError

from agent_bridge.acp_client import AcpClient
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.models import ResumeSessionRequest, RetainedRecoveryRequest
from agent_bridge.resume_preferences import (
    CAPABILITY,
    CAPABILITY_VERSION,
    apply_live_session_preferences,
    apply_verified_resume_preferences,
    normalize_resume_preferences,
    persist_session_overrides,
)
from agent_bridge.session_lifecycle_cli import _cmd_resume
from agent_bridge.session_status import SessionStatus


def _option(opt_id: str, current: str, values: list[str]) -> dict[str, object]:
    return {
        "id": opt_id,
        "currentValue": current,
        "options": [{"value": v} for v in values],
    }


_Handler = Callable[[str, str, str], Any]


class _FakeConnection:
    def __init__(self, handler: _Handler, load_handler: Callable[..., Any] | None = None) -> None:
        self._handler = handler
        self._load_handler = load_handler
        self.calls: list[tuple[str, str, str]] = []
        self.load_calls: int = 0

    async def set_config_option(self, *, config_id: str, session_id: str, value: str) -> Any:
        self.calls.append((config_id, session_id, value))
        return self._handler(config_id, session_id, value)

    async def load_session(self, *, cwd: str, session_id: str, mcp_servers: Any = None) -> Any:
        self.load_calls += 1
        if self._load_handler is not None:
            return self._load_handler(cwd=cwd, session_id=session_id, mcp_servers=mcp_servers)
        return SimpleNamespace(config_options=[])


def _make_client(
    *,
    preference_source: str = "caller-settings",
    confirmed: dict[str, str] | None = None,
    resume_preferences: dict[str, str] | None = None,
    handler: _Handler | None = None,
    load_handler: Callable[..., Any] | None = None,
) -> tuple[AcpClient, list[tuple[str, dict[str, object]]], _FakeConnection]:
    events: list[tuple[str, dict[str, object]]] = []
    client = AcpClient(
        on_event=lambda name, data: events.append((name, data)),
        preference_source=preference_source,
        confirmed_preferences=confirmed,
        resume_preferences=resume_preferences,
    )
    conn = _FakeConnection(
        handler or (lambda *_args: SimpleNamespace(config_options=[])),
        load_handler=load_handler,
    )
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
            retained_recovery=RetainedRecoveryRequest(
                version=1,
                operation_id="op-1",
                journal_key="a" * 64,
                native_session_id="native-1",
                head_revision=1,
                bridge_installation="/bridge",
            ),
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

    def handler(config_id: str, _sid: str, value: str) -> Any:
        state[config_id] = value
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
    assert (
        "model_applied",
        {"model": "gpt-6.2-sol", "reasoning_effort": "high", "context": "long_context"},
    ) in events
    assert any(name == "preference_selected" and data["model"] == "gpt-6.2-sol" for name, data in events)


@pytest.mark.asyncio
async def test_interrupted_allocation_new_session_applies_resume_preferences() -> None:
    state = {"model": "gemini-4-neon", "reasoning_effort": "medium"}

    def handler(config_id: str, _sid: str, value: str) -> Any:
        state[config_id] = value
        return SimpleNamespace(config_options=[
            _option("model", state["model"], ["gemini-4-neon", "gpt-6.2-sol"]),
            _option("reasoning_effort", state["reasoning_effort"], ["medium", "high"]),
        ])

    client, _events, conn = _make_client(
        preference_source="caller-settings",
        resume_preferences={"model": "gpt-6.2-sol", "reasoning_effort": "high"},
        handler=handler,
    )
    options = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "medium", ["medium", "high"]),
    ]
    # Interrupted allocation resumes via new_session() which calls _apply_model_config(..., resuming=False).
    await client._apply_model_config(options, resuming=False)
    assert [c[0] for c in conn.calls] == ["model", "reasoning_effort"]
    assert client.confirmed_preferences["model"] == "gpt-6.2-sol"
    assert client.confirmed_preferences["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_no_override_resume_preserves_15772_confirmed_preferences() -> None:
    calls: list[tuple[str, str, str]] = []

    def handler(config_id: str, sid: str, value: str) -> Any:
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
    client.model_override = "gpt-6.2-sol"
    options = [_option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"])]
    await client._apply_model_config(options, resuming=True)
    assert calls == []
    assert client.confirmed_preferences == {"model": "gemini-4-neon"}


@pytest.mark.asyncio
async def test_partial_apply_effort_failure_reverts_model_and_suppresses_config_option_updates() -> None:
    from acp.schema import ConfigOptionUpdate

    state = {"model": "gemini-4-neon", "reasoning_effort": "medium"}
    client_ref: list[AcpClient] = []

    def handler(config_id: str, _sid: str, value: str) -> Any:
        if config_id == "model":
            state["model"] = value
            opts = [
                _option("model", state["model"], ["gemini-4-neon", "gpt-6.2-sol"]),
                _option("reasoning_effort", state["reasoning_effort"], ["low", "medium"]),
            ]
            # Simulate an intermediate ConfigOptionUpdate arriving during the model RPC.
            update = ConfigOptionUpdate.model_construct(config_options=opts)
            client_ref[0]._handle_session_update(update)
            return SimpleNamespace(config_options=opts)
        raise RuntimeError("boom")

    client, events, conn = _make_client(
        preference_source="caller-settings",
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "medium"},
        handler=handler,
    )
    client_ref.append(client)
    options = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "medium", ["low", "medium"]),
    ]

    with pytest.raises(PreferenceApplicationError, match="reasoning_effort=high"):
        await apply_verified_resume_preferences(
            client, options,
            requested={"model": "gpt-6.2-sol", "reasoning_effort": "high"},
            target_mode=False,
        )

    assert state["model"] == "gemini-4-neon"
    assert [c[:3:2] for c in conn.calls] == [("model", "gpt-6.2-sol"), ("model", "gemini-4-neon")]
    assert not any(name in {"usage_update", "model_applied", "preference_selected"} for name, _ in events)
    assert client.confirmed_preferences == {"model": "gemini-4-neon", "reasoning_effort": "medium"}


@pytest.mark.asyncio
async def test_context_mutation_without_readback_fails_closed() -> None:
    def handler(config_id: str, _sid: str, value: str) -> Any:
        if config_id == "model":
            return SimpleNamespace(config_options=[
                _option("model", value, ["gemini-4-neon", "gpt-6.2-sol"]),
                _option("context", "default", ["default", "long_context"]),
            ])
        # Context restore returns missing readback — must fail closed rather than trust stale snapshot.
        return SimpleNamespace(config_options=None)

    client, events, _conn = _make_client(
        preference_source="caller-settings",
        confirmed={"model": "gemini-4-neon", "context": "long_context"},
        handler=handler,
    )
    options = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("context", "default", ["default", "long_context"]),
    ]
    with pytest.raises(PreferenceApplicationError, match="readback-unavailable"):
        await apply_verified_resume_preferences(
            client, options, requested={"model": "gpt-6.2-sol"}, target_mode=False,
        )
    assert not any(name in {"usage_update", "preference_selected"} for name, _ in events)


@pytest.mark.asyncio
async def test_model_only_override_preserves_advertised_effort_even_without_confirmed_snapshot() -> None:
    state = {"model": "gemini-4-neon", "reasoning_effort": "xhigh"}

    def handler(config_id: str, _sid: str, value: str) -> Any:
        state[config_id] = value
        efforts = ["low", "medium"] if state["model"] == "small-model" else ["medium", "xhigh"]
        eff_val = "medium" if state["model"] == "small-model" else "xhigh"
        return SimpleNamespace(config_options=[
            _option("model", state["model"], ["gemini-4-neon", "small-model"]),
            _option("reasoning_effort", eff_val, efforts),
        ])

    # Empty confirmed_preferences (older/imported session): advertised effort must still be preserved/verified.
    client, events, _conn = _make_client(
        preference_source="caller-settings",
        confirmed={},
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


# -- Quiescent live idle switching, reattached host options & busy refusal ---


@pytest.mark.asyncio
async def test_apply_live_session_preferences_refreshes_reattached_options_and_enforces_quiescence() -> None:
    state = {"model": "gemini-4-neon", "reasoning_effort": "medium"}

    def handler(config_id: str, _sid: str, value: str) -> Any:
        state[config_id] = value
        return SimpleNamespace(config_options=[
            _option("model", state["model"], ["gemini-4-neon", "gpt-6.2-sol"]),
            _option("reasoning_effort", state["reasoning_effort"], ["medium", "high"]),
        ])

    def load_handler(**_kwargs: Any) -> Any:
        return SimpleNamespace(config_options=[
            _option("model", state["model"], ["gemini-4-neon", "gpt-6.2-sol"]),
            _option("reasoning_effort", state["reasoning_effort"], ["medium", "high"]),
        ])

    client, _events, conn = _make_client(
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "medium"},
        handler=handler,
        load_handler=load_handler,
    )
    # Simulate reattached live Host where _verified_options is initially None.
    client._verified_options = None
    client._prompt_lock = asyncio.Lock()
    client._prompt_in_flight = False
    client._loading_session = False
    client._out_of_turn_open = False
    client._process = SimpleNamespace(returncode=None)  # type: ignore[assignment]

    session = SimpleNamespace(
        session_id="sess-idle",
        acp_session_id="acp-sess-1",
        status=SessionStatus.IDLE,
        client=client,
        target=SimpleNamespace(cwd="."),
        mcp_servers=[],
        _prompt_task=None,
        model_override="gemini-4-neon",
        effort_override="medium",
        active_background_tasks=[],
        active_background_shells=[],
        active_schedules=[],
        queued_prompts=0,
        public_state=lambda: (SessionStatus.IDLE, True, None),
    )

    effective = await apply_live_session_preferences(
        session,  # type: ignore[arg-type]
        {"model": "gpt-6.2-sol", "reasoning_effort": "high"},
    )
    assert conn.load_calls == 1
    assert effective["model"] == "gpt-6.2-sol"
    assert effective["reasoning_effort"] == "high"

    # Background task makes session non-quiescent via evaluate_session_quiescence -> refused.
    session.active_background_tasks = ["bg-1"]
    with pytest.raises(ValueError, match="not quiescent idle"):
        await apply_live_session_preferences(
            session,  # type: ignore[arg-type]
            {"model": "gemini-4-neon"},
        )


def test_persist_session_overrides_preserves_existing_config_json_keys() -> None:
    stored: dict[str, object] = {}

    class _FakeDB:
        def get_session(self, _sid: str) -> dict[str, Any]:
            return {"config_json": json.dumps({"dispatch_origin": {"task_id": "t1"}, "mcp_servers": []})}

        def execute_write(self, _sql: str, params: tuple[Any, ...]) -> None:
            stored["config_json"] = json.loads(str(params[0]))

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
    facade._legacy = legacy
    def _resolve(ref: str, *, exact: bool = False) -> Any:
        del exact
        return None if ref == "leg-1" else SimpleNamespace(session_id="v2-1")
    setattr(facade, "_resolve_v2_record", _resolve)

    res = await facade.resume_session("leg-1", model="gpt-6.2-sol", effort="high")
    assert res == "legacy-ok"
    assert legacy.resume_session.await_args.kwargs["model"] == "gpt-6.2-sol"
    assert legacy.resume_session.await_args.kwargs["effort"] == "high"

    with pytest.raises(ValueError, match="core_v2"):
        await facade.resume_session("v2-1", model="gpt-6.2-sol")


def test_client_resume_session_fails_closed_without_capability_and_sends_body_when_advertised() -> None:
    client = BridgeClient("http://127.0.0.1:1", token="tok")
    requests: list[tuple[str, str, object]] = []

    def fake_request(method: str, path: str, body: Any = None, **_kwargs: Any) -> dict[str, Any]:
        requests.append((method, path, body))
        if path == "/health":
            return {"protocol_version": 99, "capabilities": {}}
        return {"session_id": "s1", "status": "idle"}

    client._request = fake_request  # type: ignore[method-assign]
    with pytest.raises(BridgeClientError, match=CAPABILITY):
        client.resume_session("s1", model="gpt-6.2-sol", effort="high")
    assert all(path != "/api/v1/sessions/s1/resume" for _, path, _ in requests)

    requests.clear()

    def fake_supported(method: str, path: str, body: Any = None, **_kwargs: Any) -> dict[str, Any]:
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


@pytest.mark.asyncio
async def test_guarded_resume_applies_overrides_on_live_registered_cold_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext
    from agent_bridge import cold_outages

    applied: list[dict[str, str]] = []
    persisted: list[tuple[str | None, str | None]] = []
    reconnected: list[str] = []

    async def fake_apply(session: Any, requested: dict[str, str], *, manager: Any = None) -> dict[str, str]:
        del session, manager
        applied.append(dict(requested))
        return dict(requested)

    def fake_persist(_db: Any, _session: Any, *, model: str | None = None, effort: str | None = None) -> None:
        persisted.append((model, effort))

    async def fake_reconnect(_manager: Any, session: Any, _row: Any) -> None:
        # Overrides MUST have been applied BEFORE reconnect runs!
        assert applied == [{"model": "gpt-6.2-sol", "reasoning_effort": "high"}]
        reconnected.append(session.session_id)

    monkeypatch.setattr("agent_bridge.resume_preferences.apply_live_session_preferences", fake_apply)
    monkeypatch.setattr("agent_bridge.resume_preferences.persist_session_overrides", fake_persist)
    monkeypatch.setattr(cold_outages, "latest", lambda _db, _sid: {"state": "pending"})
    monkeypatch.setattr(cold_outages, "_assert_recovery_current", lambda _m, _s: None)
    monkeypatch.setattr(cold_outages, "operation", lambda _m, _s: nullcontext())
    monkeypatch.setattr(
        cold_outages, "claim",
        lambda _m, _s: {"recovery_phase": "registered", "state": "pending", "replacement_json": None},
    )
    monkeypatch.setattr(cold_outages, "reconnect", fake_reconnect)

    session = SimpleNamespace(
        session_id="cold-1",
        client=SimpleNamespace(is_running=True),
        _lifecycle_lock=asyncio.Lock(),
    )
    manager = SimpleNamespace(
        db=object(),
        _resolve_ref=lambda sid: sid,
        get_session=lambda _sid: session,
    )

    @cold_outages.guarded_resume
    async def inner(_mgr: Any, _sid: str, **_kwargs: Any) -> Any:
        raise AssertionError("inner should not run when live replacement handles resume")

    res = await inner(manager, "cold-1", model="gpt-6.2-sol", effort="high")
    assert res is session
    assert applied == [{"model": "gpt-6.2-sol", "reasoning_effort": "high"}]
    assert persisted == [("gpt-6.2-sol", "high")]
    assert reconnected == ["cold-1"]

    # Also verify a live already-reconnected replacement applies overrides before returning.
    applied.clear()
    persisted.clear()
    monkeypatch.setattr(
        cold_outages, "claim",
        lambda _m, _s: {"recovery_phase": "registered", "state": "reconnected", "replacement_json": None},
    )
    monkeypatch.setattr("agent_bridge.managed_stop_state.manual_resume_admitted", lambda *_a: False)
    monkeypatch.setattr(cold_outages, "_stop_token", lambda *_a: None)
    res2 = await inner(manager, "cold-1", model="gpt-6.2-sol", effort="high")
    assert res2 is session
    assert applied == [{"model": "gpt-6.2-sol", "reasoning_effort": "high"}]
    assert persisted == [("gpt-6.2-sol", "high")]


@pytest.mark.asyncio
async def test_failed_mutation_invalidates_cached_options_so_next_resume_must_reload() -> None:
    def handler(config_id: str, _sid: str, _value: str) -> Any:
        del config_id
        # Returns no readback after mutating live state.
        return SimpleNamespace(config_options=None)

    client, _events, _conn = _make_client(
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "low"},
        handler=handler,
    )
    initial = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "low", ["low", "high"]),
    ]
    client._verified_options = initial

    with pytest.raises(PreferenceApplicationError, match="readback-unavailable"):
        await apply_verified_resume_preferences(
            client, initial, requested={"reasoning_effort": "high"}, target_mode=False,
        )
    # Stale cache MUST be invalidated so a subsequent request for "low" cannot skip the RPC.
    assert client._verified_options is None


@pytest.mark.asyncio
async def test_final_readback_verifies_preserved_context_tier_alias() -> None:
    def handler(config_id: str, _sid: str, value: str) -> Any:
        if config_id == "model":
            # Switching model silently resets context_tier to default.
            return SimpleNamespace(config_options=[
                _option("model", value, ["gemini-4-neon", "gpt-6.2-sol"]),
                _option("context_tier", "default", ["default", "long_context"]),
            ])
        # Context restore RPC returns valid readback still showing default (unconfirmed).
        return SimpleNamespace(config_options=[
            _option("model", "gpt-6.2-sol", ["gemini-4-neon", "gpt-6.2-sol"]),
            _option("context_tier", "default", ["default", "long_context"]),
        ])

    client, events, _conn = _make_client(
        confirmed={"model": "gemini-4-neon", "context": "long_context"},
        handler=handler,
    )
    initial = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("context_tier", "long_context", ["default", "long_context"]),
    ]

    with pytest.raises(PreferenceApplicationError, match="context=long_context"):
        await apply_verified_resume_preferences(
            client, initial, requested={"model": "gpt-6.2-sol"}, target_mode=False,
        )
    assert not any(name in {"usage_update", "preference_selected"} for name, _ in events)


def test_cli_resume_parser_routes_model_effort_to_exact_acp_resume_without_extra_selector(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import __main__ as bridge_main
    from agent_bridge import bridge_resume_cli

    parser = bridge_main.build_parser()
    args = parser.parse_args(["resume", "sess-123", "--model", "gpt-6.2-sol", "--effort", "high"])
    assert bridge_resume_cli.selected(args) is False

    seen: list[dict[str, Any]] = []

    def fake_run_resume(**kwargs: Any) -> None:
        seen.append(kwargs)

    monkeypatch.setattr("agent_bridge.resume_handoff_cli.run_resume", fake_run_resume)
    monkeypatch.setattr(bridge_main, "_get_client", lambda **_kw: MagicMock())
    _cmd_resume(args)
    assert len(seen) == 1
    assert seen[0]["target"] == "sess-123"
    assert seen[0]["model"] == "gpt-6.2-sol"
    assert seen[0]["effort"] == "high"

    # Explicit --bridge with --model remains rejected.
    bad_args = parser.parse_args(["resume", "sess-123", "--bridge", "--model", "gpt-6.2-sol"])
    with pytest.raises(SystemExit) as exc:
        _cmd_resume(bad_args)
    assert exc.value.code == 2


@pytest.mark.asyncio
async def test_hosted_connect_error_unwraps_preference_error_to_409_and_preserves_pending_cleanup() -> None:
    from fastapi import HTTPException
    from agent_bridge.connect import ConnectError, ConnectStage
    from agent_bridge.resume_preferences import unwrap_preference_error
    from agent_bridge.routes.session_resume import resume_session as route_resume
    from agent_bridge.session_host.spawner import RemoteSpawnCleanupPendingError

    cause = PreferenceApplicationError("resume preference override not verified: model=bad (not-offered)")
    wrapped = ConnectError(ConnectStage.LAUNCH_ACP, "hosted load failed", cause=cause)
    wrapped.__cause__ = cause
    assert unwrap_preference_error(wrapped) is cause

    # Pending cleanup wrapping a preference error must NOT be downgraded to a preference 409.
    pending = RemoteSpawnCleanupPendingError("cleanup inconclusive")
    pending.__cause__ = wrapped
    assert unwrap_preference_error(pending) is None

    mgr = MagicMock()
    mgr.resume_session = AsyncMock(side_effect=wrapped)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_manager=mgr, ready=True)))
    with pytest.raises(HTTPException) as exc:
        await route_resume("s1", req, ResumeSessionRequest(model="bad", effort="high"))  # type: ignore[arg-type]
    assert exc.value.status_code == 409
    assert "not-offered" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_ordinary_caller_config_rpc_failure_invalidates_verified_options_for_later_resume() -> None:
    calls: list[tuple[str, str]] = []
    live_effort = {"value": "low"}

    def handler(config_id: str, _sid: str, value: str) -> Any:
        calls.append((config_id, value))
        if config_id == "reasoning_effort" and value == "high":
            live_effort["value"] = "high"
            # Mutated live state, then returned no readback.
            return SimpleNamespace(config_options=None)
        live_effort["value"] = value
        return SimpleNamespace(config_options=[
            _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
            _option("reasoning_effort", live_effort["value"], ["low", "high"]),
        ])

    client, _events, conn = _make_client(
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "low"},
        handler=handler,
    )
    initial = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "low", ["low", "high"]),
    ]
    client._verified_options = initial

    # Ordinary caller-settings application mutates effort to high without readback.
    await client._apply_model_config(
        initial,
        caller_preferences={"model": "gemini-4-neon", "reasoning_effort": "high"},
    )
    assert client._verified_options is None

    # Later live resume requesting the previously cached "low" must reload options
    # (discovering live effort is "high") and issue set_config_option instead of skipping.
    conn.load_session = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(config_options=[
            _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
            _option("reasoning_effort", live_effort["value"], ["low", "high"]),
        ])
    )
    session = SimpleNamespace(
        session_id="s-ord-1",
        acp_session_id="acp-1",
        status=SessionStatus.IDLE,
        client=client,
        _prompt_task=None,
        target=SimpleNamespace(cwd="."),
        mcp_servers=None,
    )
    client._process = SimpleNamespace(returncode=None)  # type: ignore[assignment]
    client._prompt_lock = asyncio.Lock()
    client._loading_session = False
    client._out_of_turn_open = False
    client._prompt_in_flight = False
    client.preference_source = "caller-settings"

    eff = await apply_live_session_preferences(session, {"reasoning_effort": "low"})  # type: ignore[arg-type]
    assert conn.load_session.await_count == 1
    assert ("reasoning_effort", "low") in calls
    assert eff["reasoning_effort"] == "low"


@pytest.mark.asyncio
async def test_live_resume_preferences_timeout_bounds_rpc_and_does_not_replay_rollback() -> None:
    calls: list[tuple[str, str]] = []

    async def hanging_set_config_option(
        *, config_id: str, session_id: str, value: str,
    ) -> Any:
        del session_id
        calls.append((config_id, value))
        if config_id == "model":
            return SimpleNamespace(config_options=[
                _option("model", value, ["gemini-4-neon", "gpt-6.2-sol"]),
                _option("reasoning_effort", "low", ["low", "high"]),
            ])
        await asyncio.sleep(5.0)
        return None

    client, events, conn = _make_client(
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "low"},
    )
    conn.set_config_option = hanging_set_config_option  # type: ignore[method-assign]
    client._verified_options = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "low", ["low", "high"]),
    ]
    client._process = SimpleNamespace(returncode=None)  # type: ignore[assignment]
    client._prompt_lock = asyncio.Lock()
    client._loading_session = False
    client._out_of_turn_open = False
    client._prompt_in_flight = False
    client.preference_source = "caller-settings"

    session = SimpleNamespace(
        session_id="s-timeout-1",
        acp_session_id="acp-1",
        status=SessionStatus.IDLE,
        client=client,
        _prompt_task=None,
    )

    with pytest.raises(PreferenceApplicationError, match="timed out with unknown live effects"):
        await apply_live_session_preferences(
            session,  # type: ignore[arg-type]
            {"model": "gpt-6.2-sol", "reasoning_effort": "high"},
            timeout=0.05,
        )

    assert not client._prompt_lock.locked()
    assert client._verified_options is None
    # Model was mutated and effort timed out; rollback must NOT be automatically replayed.
    assert calls == [("model", "gpt-6.2-sol"), ("reasoning_effort", "high")]
    fallback_events = [payload for name, payload in events if name == "model_fallback"]
    assert len(fallback_events) == 1
    fallbacks = fallback_events[0]["fallbacks"]
    assert isinstance(fallbacks, list) and fallbacks[0]["reason"] == "rpc-timeout"


@pytest.mark.asyncio
async def test_fresh_child_resume_bounds_hanging_preference_rpc_as_preference_error() -> None:
    calls: list[tuple[str, str]] = []

    async def hanging_set_config_option(
        *, config_id: str, session_id: str, value: str,
    ) -> Any:
        del session_id
        calls.append((config_id, value))
        await asyncio.sleep(5.0)
        return None

    client, events, conn = _make_client(
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "low"},
        resume_preferences={"model": "gpt-6.2-sol"},
    )
    conn.set_config_option = hanging_set_config_option  # type: ignore[method-assign]
    setattr(client, "_resume_preferences_timeout_s", 0.05)

    initial = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "low", ["low", "high"]),
    ]
    # Fresh-child resume must raise terminal PreferenceApplicationError (HTTP 409),
    # not a plain TimeoutError that would trigger session retries or HTTP 504.
    with pytest.raises(PreferenceApplicationError, match="timed out with unknown live effects"):
        await client._apply_model_config(initial, resuming=True)
    assert calls == [("model", "gpt-6.2-sol")]
    assert client._verified_options is None
    fallback_events = [payload for name, payload in events if name == "model_fallback"]
    assert len(fallback_events) == 1
    fallbacks = fallback_events[0]["fallbacks"]
    assert isinstance(fallbacks, list) and fallbacks[0]["reason"] == "rpc-timeout"


@pytest.mark.asyncio
async def test_hosted_resume_bounds_preference_rpc_within_short_startup_budget() -> None:
    from agent_bridge.connect import ConnectError, ConnectStage
    from agent_bridge.resume_preferences import (
        bound_resume_preferences_timeout,
        unwrap_preference_error,
    )

    async def hanging_set_config_option(
        *, config_id: str, session_id: str, value: str,
    ) -> Any:
        del config_id, session_id, value
        await asyncio.sleep(5.0)
        return None

    client, _events, conn = _make_client(
        confirmed={"model": "gemini-4-neon", "reasoning_effort": "low"},
        resume_preferences={"model": "gpt-6.2-sol"},
    )
    conn.set_config_option = hanging_set_config_option  # type: ignore[method-assign]
    short_startup_timeout = 0.2
    bound_resume_preferences_timeout(client, short_startup_timeout)

    initial = [
        _option("model", "gemini-4-neon", ["gemini-4-neon", "gpt-6.2-sol"]),
        _option("reasoning_effort", "low", ["low", "high"]),
    ]

    # Simulate a slow native load consuming >60% of the outer startup budget before
    # a hanging set_config_option RPC; the absolute deadline captured before load
    # MUST still raise terminal PreferenceApplicationError before outer_timeout fires.
    async def slow_load_then_apply() -> None:
        await asyncio.sleep(0.14)
        await client._apply_model_config(initial, resuming=True)

    with pytest.raises(PreferenceApplicationError, match="timed out with unknown live effects") as exc_info:
        await asyncio.wait_for(
            slow_load_then_apply(),
            timeout=short_startup_timeout,
        )
    wrapped = ConnectError(ConnectStage.LAUNCH_ACP, "hosted load failed", cause=exc_info.value)
    wrapped.__cause__ = exc_info.value
    assert unwrap_preference_error(wrapped) is exc_info.value
