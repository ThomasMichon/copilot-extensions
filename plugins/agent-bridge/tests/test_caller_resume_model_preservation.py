"""Tests that caller-settings ACP sessions preserve confirmed model/effort/context on Resume."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Awaitable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from acp.schema import ConfigOptionUpdate
from agent_remote_driver.session_preferences import client_preferences

from agent_bridge.acp_client import AcpClient


def _run(awaitable: Awaitable[None]) -> None:
    async def _scenario() -> None:
        await awaitable

    asyncio.run(_scenario())


def _options(
    *, model: str = "gpt-6.1-sol", effort: str = "medium", context: str = "default",
) -> list[dict[str, Any]]:
    return [
        {
            "id": "model",
            "currentValue": model,
            "options": [
                {"value": "gpt-6.1-sol"},
                {"value": "gpt-6.2-astra"},
                {"value": "gemini-4-neon"},
                {"value": "auto"},
            ],
        },
        {
            "id": "reasoning_effort",
            "currentValue": effort,
            "options": [
                {"value": "low"},
                {"value": "medium"},
                {"value": "high"},
            ],
        },
        {
            "id": "context",
            "currentValue": context,
            "options": [
                {"value": "default"},
                {"value": "long_context"},
            ],
        },
    ]


def _make_client(
    options_state: list[dict[str, Any]],
    events: list[tuple[str, dict[str, Any]]],
    **kwargs: Any,
) -> tuple[AcpClient, MagicMock]:
    client = AcpClient(on_event=lambda kind, data: events.append((kind, data)), **kwargs)
    conn = MagicMock()

    async def set_option(*, config_id: str, session_id: str, value: str) -> SimpleNamespace:
        for opt in options_state:
            if opt["id"] == config_id:
                opt["currentValue"] = value
        return SimpleNamespace(config_options=copy.deepcopy(options_state))

    conn.set_config_option = AsyncMock(side_effect=set_option)
    client._connection = conn
    client._acp_session_id = "acp-sess-1"
    return client, conn


def test_caller_settings_resume_preserves_confirmed_selection_over_ambient_and_initial_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Ambient settings and initial create override want gpt-6.1-sol/medium,
    # while the user switched mid-session to gpt-6.2-astra/high/long_context.
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "gpt-6.1-sol", "reasoning_effort": "medium"},
    )
    events: list[tuple[str, dict[str, Any]]] = []
    state = _options(model="gpt-6.1-sol", effort="medium", context="default")
    client, conn = _make_client(
        state,
        events,
        model_override="gpt-6.1-sol",
        effort_override="medium",
        confirmed_preferences={
            "model": "gpt-6.2-astra",
            "reasoning_effort": "high",
            "context": "long_context",
        },
    )

    _run(client._apply_model_config(copy.deepcopy(state), resuming=True))

    calls = {
        c.kwargs["config_id"]: c.kwargs["value"]
        for c in conn.set_config_option.call_args_list
    }
    assert calls == {
        "model": "gpt-6.2-astra",
        "reasoning_effort": "high",
        "context": "long_context",
    }
    assert client.confirmed_preferences == {
        "model": "gpt-6.2-astra",
        "reasoning_effort": "high",
        "context": "long_context",
    }


def test_caller_settings_initial_apply_emits_preference_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "gemini-4-neon", "reasoning_effort": "high"},
    )
    events: list[tuple[str, dict[str, Any]]] = []
    state = _options(model="gpt-6.1-sol", effort="medium", context="long_context")
    client, _ = _make_client(state, events)

    _run(client._apply_model_config(copy.deepcopy(state), resuming=False))

    selected = [data for kind, data in events if kind == "preference_selected"]
    assert selected == [{
        "model": "gemini-4-neon",
        "reasoning_effort": "high",
        "context": "long_context",
    }]


def test_client_preferences_loads_confirmed_selection_for_caller_settings() -> None:
    class _FakeDB:
        def flush(self) -> None:
            return None

        def execute_read(self, _sql: str, _params: tuple[str, ...]) -> list[dict[str, str]]:
            payload = json.dumps({"model": "gpt-6.2-astra", "reasoning_effort": "high"})
            return [{"data_json": payload}]

    target = SimpleNamespace(env={})
    prefs = client_preferences(target, _FakeDB(), "bridge-sess-1")
    assert prefs == {
        "preference_source": "caller-settings",
        "confirmed_preferences": {"model": "gpt-6.2-astra", "reasoning_effort": "high"},
    }


def test_caller_settings_live_config_update_persists_and_survives_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "agent_bridge.acp_client.resolve_acp_model_config",
        lambda: {"model": "gpt-6.1-sol", "reasoning_effort": "medium"},
    )
    events: list[tuple[str, dict[str, Any]]] = []
    state = _options(model="gpt-6.1-sol", effort="medium", context="long_context")
    client, _ = _make_client(state, events)

    # Initial launch confirms gpt-6.1-sol / medium.
    _run(client._apply_model_config(copy.deepcopy(state), resuming=False))
    assert client.confirmed_preferences["model"] == "gpt-6.1-sol"

    # Mid-session live ConfigOptionUpdate switches to gpt-6.2-astra / high.
    updated_opts = _options(model="gpt-6.2-astra", effort="high", context="long_context")
    client._handle_session_update(
        ConfigOptionUpdate.model_validate({
            "sessionUpdate": "config_option_update",
            "configOptions": [
                {
                    "id": opt["id"],
                    "name": opt["id"],
                    "type": "select",
                    "currentValue": opt["currentValue"],
                    "options": [
                        {"value": ch["value"], "name": ch["value"]}
                        for ch in opt["options"]
                    ],
                }
                for opt in updated_opts
            ],
        })
    )
    assert client.confirmed_preferences == {
        "model": "gpt-6.2-astra",
        "reasoning_effort": "high",
        "context": "long_context",
    }
    latest_selected = [data for kind, data in events if kind == "preference_selected"][-1]
    assert latest_selected == client.confirmed_preferences

    # Subsequent Resume restores the live-updated model, not the initial gpt-6.1-sol snapshot.
    resumed_events: list[tuple[str, dict[str, Any]]] = []
    resumed_state = _options(model="gpt-6.1-sol", effort="medium", context="default")
    resumed, resumed_conn = _make_client(
        resumed_state,
        resumed_events,
        confirmed_preferences=latest_selected,
    )
    _run(resumed._apply_model_config(copy.deepcopy(resumed_state), resuming=True))
    resumed_calls = {
        c.kwargs["config_id"]: c.kwargs["value"]
        for c in resumed_conn.set_config_option.call_args_list
    }
    assert resumed_calls == {
        "model": "gpt-6.2-astra",
        "reasoning_effort": "high",
        "context": "long_context",
    }

