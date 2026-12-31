"""Actor-free completed-result provenance controls."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SOURCE = "plugins/agent-bridge/src/agent_bridge/native_content_origin.py"


@pytest.fixture
def origin(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "_bridge_content_origin", Path(__file__).resolve().parents[2] / SOURCE,
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def completed_row(origin: ModuleType) -> dict[str, Any]:
    row: dict[str, Any] = {
        "session_id": "managed", "turn_index": 2, "response_text": "native answer",
        "stop_reason": "end_turn", "completed_at": 3.25,
    }
    row["native_content_origin_json"] = origin.completed_origin(
        **row, native_session_id="native",
    )
    restored: dict[str, Any] = json.loads(json.dumps(row))
    return restored


@pytest.mark.parametrize("changed", [
    "session_id", "turn_index", "response_text", "stop_reason", "completed_at", "native",
])
def test_serialized_content_origin_refuses_changed_binding(
    origin: ModuleType, changed: str,
) -> None:
    row = completed_row(origin)
    assert origin.has_completed_origin(row, "native") is True
    if changed == "native":
        assert origin.has_completed_origin(row, "other") is False
    else:
        row[changed] = {"turn_index": 3, "completed_at": 4.25}.get(changed, "other")
        assert origin.has_completed_origin(row, "native") is False


@pytest.mark.parametrize("stored", [
    None, "", "null", "[]", "{", '{"version":true}', '{"version":2}',
])
def test_legacy_or_unknown_origin_never_authenticates_content(
    origin: ModuleType, stored: str | None,
) -> None:
    row = completed_row(origin)
    row["native_content_origin_json"] = stored
    assert origin.has_completed_origin(row, "native") is False


def test_captured_client_and_native_identity_are_both_required(origin: ModuleType) -> None:
    client = SimpleNamespace(acp_session_id="native")
    session = SimpleNamespace(client=client, acp_session_id="native")
    source = origin.capture_source(session)
    assert source is not None and source.matches(session)
    session.client = SimpleNamespace(acp_session_id="native")
    assert not source.matches(session)
    session.client = client
    session.acp_session_id = "other"
    assert not source.matches(session)
    assert origin.capture_source(session) is None
    session.acp_session_id = "native"
    client.acp_session_id = "other"
    assert not source.matches(session)
    assert origin.capture_source(session) is None
