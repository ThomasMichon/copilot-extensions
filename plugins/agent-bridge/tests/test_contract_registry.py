"""Immutable fixture assertions for the agent-bridge contract registry."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import subprocess
import struct
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, TypedDict, cast

import pytest
import agent_bridge_contract_registry as registry_codec
from fastapi import HTTPException, Request

from agent_bridge import protocol as bridge_protocol
from agent_bridge.agent_registry import AgentResolver
from agent_bridge.db import Database
from agent_bridge.models import StartSessionResponse
from agent_bridge.routes import health as health_route
from agent_bridge.routes.sessions import start_session
from agent_bridge.session_start_models import StartSessionRequest
from agent_remote_driver.session_host import protocol as host_protocol

pytestmark = pytest.mark.guard

CONTRACT = Path(__file__).resolve().parents[1] / "contract"
REPO = Path(__file__).resolve().parents[3]
SESSION_HOST_PROTOCOL_PATH = (
    "plugins/agent-bridge/src/agent_bridge/session_host/protocol.py"
)
_GIT_ENV_NAMES = {
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_PREFIX",
    "GIT_SUPER_PREFIX",
    "GIT_QUARANTINE_PATH",
    "GIT_NAMESPACE",
    "GIT_CONFIG",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_NOSYSTEM",
    "GIT_CONFIG_COUNT",
}
_GIT_CREATION_FLAGS = 0
if sys.platform == "win32":
    _GIT_CREATION_FLAGS = subprocess.CREATE_NO_WINDOW


class _GitOptions(TypedDict):
    check: bool
    capture_output: bool
    text: Literal[True]
    env: dict[str, str]
    timeout: int
    creationflags: int


def _fixture(relative: str) -> dict[str, Any]:
    if relative == "registry.json":
        return registry_codec.load(REPO).materialized
    return cast(dict[str, Any], json.loads((CONTRACT / relative).read_text(encoding="utf-8")))


def test_http_declared_generation_matches_current_fixture() -> None:
    fixture = _fixture("fixtures/http/current/startup-observation-generation-46.json")
    body = fixture["response"]
    assert body["protocol_version"] == bridge_protocol.STARTUP_PROGRESS_PROTOCOL_VERSION
    assert body["min_protocol_version"] == bridge_protocol.HTTP_PROTOCOL_MIN_SUPPORTED


def test_http_declared_generation_matches_current_control_input() -> None:
    fixture = _fixture("inputs/http47/negotiated-drain.json")
    body = fixture["advertised"]
    assert body["protocol_version"] == bridge_protocol.NEGOTIATED_DRAIN_PROTOCOL_VERSION
    assert (
        body["min_protocol_version"]
        == bridge_protocol.HTTP_PROTOCOL_MIN_SUPPORTED
    )
    previous = _fixture("fixtures/http/current/ordinary-native-admission-generation-45.json")
    assert previous["response"]["protocol_version"] == bridge_protocol.KEYED_NATIVE_PROMPT_PROTOCOL_VERSION


def test_native_resume_does_not_reuse_the_published_receipt_generation() -> None:
    assert bridge_protocol.REMOTE_ACP_PROTOCOL_VERSION == 38
    assert bridge_protocol.LIVE_MESSAGE_RECEIPT_PROTOCOL_VERSION == 39
    assert bridge_protocol.WORKTREE_NATIVE_RESUME_PROTOCOL_VERSION == 40
    assert bridge_protocol.REMOTE_ACP_TARGETS_PROTOCOL_VERSION == 41
    assert bridge_protocol.REMOTE_ACP_OWNERSHIP_PROTOCOL_VERSION == 43
    assert bridge_protocol.PLUGIN_READINESS_PROTOCOL_VERSION == 44
    assert bridge_protocol.KEYED_NATIVE_PROMPT_PROTOCOL_VERSION == 45
    assert bridge_protocol.STARTUP_PROGRESS_PROTOCOL_VERSION == 46
    assert bridge_protocol.NEGOTIATED_DRAIN_PROTOCOL_VERSION == 47
    assert (
        bridge_protocol.NEGOTIATED_DRAIN_PROTOCOL_VERSION
        > bridge_protocol.STARTUP_PROGRESS_PROTOCOL_VERSION
    )
    assert bridge_protocol.RETAINED_INBOX_PROTOCOL_VERSION == 48
    assert bridge_protocol.RETAINED_INBOX_PRODUCER_PROTOCOL_VERSION == 49
    assert bridge_protocol.RETAINED_INBOX_RECOVERY_PROTOCOL_VERSION == 50
    assert bridge_protocol.NATIVE_SEND_IDEMPOTENCY_PROTOCOL_VERSION == 51
    assert (
        bridge_protocol.HTTP_PROTOCOL_VERSION
        >= bridge_protocol.NATIVE_SEND_IDEMPOTENCY_PROTOCOL_VERSION
    )
    assert bridge_protocol.HTTP_PROTOCOL_MIN_SUPPORTED == 1


def test_attention_boundary_does_not_reuse_the_url_target_generation() -> None:
    assert bridge_protocol.REMOTE_ACP_TARGETS_PROTOCOL_VERSION == 41
    assert bridge_protocol.ATTENTION_BOUNDARY_PROTOCOL_VERSION == 42
    assert bridge_protocol.HTTP_PROTOCOL_VERSION >= bridge_protocol.ATTENTION_BOUNDARY_PROTOCOL_VERSION


def test_remote_ownership_does_not_reuse_the_attention_boundary_generation() -> None:
    assert bridge_protocol.ATTENTION_BOUNDARY_PROTOCOL_VERSION == 42
    assert bridge_protocol.REMOTE_ACP_OWNERSHIP_PROTOCOL_VERSION == 43
    assert bridge_protocol.HTTP_PROTOCOL_VERSION >= bridge_protocol.REMOTE_ACP_OWNERSHIP_PROTOCOL_VERSION


def test_startup_readiness_fixture_matches_typed_wire_and_legacy_omission() -> None:
    from agent_bridge.acquisition_contract import AcquisitionRequest
    from agent_bridge.live_controls import (
        ControlAckRequest, SET_MODE_READY_CONTROL, SetModeRequest,
    )
    from agent_bridge.live_message_models import LiveMessage, SendMessageRequest
    from agent_bridge.plugin_readiness import (
        READINESS_CONTROL, PluginReadinessRequest, PluginReadinessResult,
    )

    fixture = _fixture("fixtures/http/current/startup-plugin-readiness-generation-44.json")
    capability = fixture["capability"]
    assert capability["required_protocol_version"] == bridge_protocol.PLUGIN_READINESS_PROTOCOL_VERSION
    assert capability["readiness_control"] == READINESS_CONTROL
    assert capability["autopilot_control"] == SET_MODE_READY_CONTROL
    request = fixture["request"]
    assert SendMessageRequest.model_validate(request).model_dump(exclude_unset=True) == request
    expectation = PluginReadinessRequest.model_validate(request["plugin_readiness"])
    assert expectation.owner == "bridge"
    assert expectation.expected_session_id == request["expected_session_id"]
    result = PluginReadinessResult.model_validate(fixture["readiness_response"])
    assert result.model_dump() == fixture["readiness_response"]
    assert ControlAckRequest(ids=[1], plugin_readiness=result).plugin_readiness == result
    queued = fixture["queued_message"]
    assert LiveMessage.model_validate(queued).model_dump() == queued
    mode = {**fixture["mode_request"], "plugin_readiness": expectation.model_dump()}
    assert SetModeRequest.model_validate(mode).model_dump() == mode
    acquired = AcquisitionRequest.model_validate({
        **fixture["acquisition_request"], "plugin_readiness": expectation.model_dump(),
    })
    assert acquired.plugin_readiness == expectation
    legacy = SendMessageRequest.model_validate(fixture["legacy_request"])
    assert legacy.plugin_readiness is None
    assert "plugin_readiness" not in legacy.model_dump()
    assert "plugin_readiness" not in legacy.model_dump_json()
    assert "plugin_readiness" not in AcquisitionRequest.model_validate(
        fixture["acquisition_request"],
    ).model_dump()


@pytest.mark.parametrize("status", ["failed", "unsupported"])
def test_startup_readiness_fixture_does_not_report_failure_as_ready(status: str) -> None:
    from agent_bridge.plugin_readiness import PluginReadinessResult

    fixture = _fixture("fixtures/http/current/startup-plugin-readiness-generation-44.json")
    response = {**fixture["readiness_response"], "status": status, "cwd": None}
    assert PluginReadinessResult.model_validate(response).status == status
    with pytest.raises(ValueError):
        PluginReadinessResult.model_validate({**response, "status": "ready"})
    with pytest.raises(ValueError):
        PluginReadinessResult.model_validate({
            **fixture["readiness_response"], "missing": ["helper@bridge-controller"],
        })


def test_startup_readiness_wire_ignores_future_fields_without_relaxing_ownership() -> None:
    from agent_bridge.plugin_readiness import PluginReadinessRequest, PluginReadinessResult

    fixture = _fixture("fixtures/http/current/startup-plugin-readiness-generation-44.json")
    expected = fixture["request"]["plugin_readiness"]
    future = {
        **expected, "future_observation": "optional",
        "plugins": [{**plugin, "future_metadata": 1} for plugin in expected["plugins"]],
    }
    assert PluginReadinessRequest.model_validate(future).model_dump() == expected
    response = fixture["readiness_response"]
    assert PluginReadinessResult.model_validate({
        **response, "future_observation": "optional",
    }).model_dump() == response
    with pytest.raises(ValueError):
        PluginReadinessRequest.model_validate({**future, "owner": "operator"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    sorted(path.name for path in (CONTRACT / "fixtures/http/current").glob(
        "startup-plugin-readiness*-generation-44.json",
    )),
)
async def test_startup_golden_replays_through_public_http_and_durable_inbox(
    name: str, tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from agent_bridge.routes import live_sessions

    fixture = _fixture(f"fixtures/http/current/{name}")
    body = fixture["request"]
    session_id = body["expected_session_id"]
    expected_context = fixture["queued_message"]["plugin_readiness"]
    monkeypatch.setattr(time, "time", lambda: 100.0)
    tmp_db.register_live_session(
        session_id, machine="synthetic", cwd=body["plugin_readiness"]["cwd"],
        worktree_id="example-worktree", repo="example", branch=None, pid=None, role=None, now=100.0,
    )
    app = FastAPI()
    app.state.db = tmp_db
    app.include_router(live_sessions.router)
    base = f"/api/v1/live-sessions/{session_id}"
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        rejected = await client.post(f"{base}/messages", json={
            **body, "kind": fixture["queued_message"]["kind"],
        })
        assert rejected.status_code == 400
        assert not tmp_db.execute_read("SELECT id FROM live_messages")
        pending = asyncio.create_task(client.post(f"{base}/messages", json=body))
        try:
            for _ in range(200):
                await asyncio.sleep(0)
                controls = (await client.get(f"{base}/controls")).json()["messages"]
                if controls:
                    break
                assert not pending.done(), (await pending).text if pending.done() else name
            else:
                pytest.fail("the public golden request did not queue a readiness control")
            assert len(controls) == 1
            control = controls[0]
            assert control["id"] == fixture["readiness_response"]["control_id"]
            assert control["kind"] == fixture["capability"]["readiness_control"]
            assert json.loads(control["body"]) == expected_context
            assert not pending.done()
            assert (await client.get(f"{base}/messages?plugin_readiness=true")).json() == {"messages": []}
            observation = dict(fixture["readiness_response"])
            observation.pop("control_id")
            acknowledged = await client.post(f"{base}/controls/ack", json={
                "ids": [control["id"]], "plugin_readiness": observation,
            })
            assert acknowledged.status_code == 200 and acknowledged.json() == {"ok": True, "acked": 1}
            admitted = await asyncio.wait_for(pending, timeout=2)
            assert admitted.status_code == 200, admitted.text
            assert admitted.json() == fixture["admission_response"]
            assert (await client.get(f"{base}/messages?plugin_readiness=true")).json() == {
                "messages": [fixture["queued_message"]],
            }
            assert (await client.get(f"{base}/messages")).json() == {"messages": []}
            duplicate = await client.post(f"{base}/messages", json=body)
            assert duplicate.status_code == 200
            assert duplicate.json() == {**fixture["admission_response"], "duplicate": True}
            changed = await client.post(f"{base}/messages", json={
                **body, "plugin_readiness": {**body["plugin_readiness"], "plugins": []},
            })
            assert changed.status_code == 409
            assert len(tmp_db.execute_read(
                "SELECT id FROM live_messages WHERE kind NOT LIKE 'control:%'",
            )) == 1
        finally:
            if not pending.done():
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending


@pytest.mark.parametrize("mode", ["acp", "cli"])
@pytest.mark.parametrize("allow_retry", [True, False])
def test_native_resume_fixture_selects_mode_qualified_client_route(
    monkeypatch: pytest.MonkeyPatch, mode: str, allow_retry: bool,
) -> None:
    from agent_bridge.client import BridgeClient
    from unittest.mock import Mock

    fixture = _fixture("fixtures/http/current/native-worktree-resume-generation-40.json")
    assert fixture["capability"]["required_protocol_version"] == bridge_protocol.WORKTREE_NATIVE_RESUME_PROTOCOL_VERSION
    client = BridgeClient("http://localhost:9999", "test")
    monkeypatch.setattr(client, "daemon_supports", lambda version: version <= 40)
    request = Mock(return_value={"durable_session_id": "native-example-head", "mode": mode})
    monkeypatch.setattr(client, "_request", request)
    result = client.resume_worktree("example-worktree", mode=mode, allow_retry=allow_retry)
    request.assert_called_once_with(
        fixture["request"]["method"],
        fixture["request"]["path"].format(mode=mode),
        params=None, request_timeout=None, allow_retry=allow_retry,
    )
    assert result["durable_session_id"] == fixture["identity"]["durable_session_id"]
    assert fixture["capability"]["native_history_replacement"] is False


@pytest.mark.asyncio
async def test_owner_record_fixture_matches_real_cold_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.routes import worktree_probe, worktrees
    from unittest.mock import AsyncMock

    fixture = _fixture("fixtures/http/current/worktree-owner-record-generation-40.json")
    owner = AgentConfig(name="example", project="example")
    resolver = SimpleNamespace(agents={"example": owner})
    command = AsyncMock(return_value=json.dumps(fixture["required_owner_record"]))
    monkeypatch.setattr(worktrees, "_run_for_agent", command)
    match = await worktree_probe.probe_live_worktree(
        "example-worktree", cast(AgentResolver, resolver),
    )
    assert match is not None
    agent, entry = match
    assert agent == "example" and entry.id == "example-worktree"
    assert entry.path == fixture["required_owner_record"]["worktree"]["path"]
    command.assert_awaited_once_with("example", owner, resolver, fixture["owner_query"])


def test_provider_creation_fixture_requires_explicit_capability() -> None:
    fixture = _fixture("fixtures/http/current/provider-creation-generation-36.json")
    request = StartSessionRequest.model_validate(fixture["request"]["json"])
    assert request.provider_instance and request.creation_key
    assert fixture["capability"]["provider_creation"] == bridge_protocol.PROVIDER_CREATION_PROTOCOL_VERSION
    response = StartSessionResponse.model_validate(fixture["response"])
    assert response.creation is not None
    assert response.creation["native_session_id"] and response.creation["venue"]["instance_id"]
    assert response.creation["venue"]["capabilities"]["instance_pinned_exec"] is True
    assert "worktree" not in response.creation
    assert StartSessionRequest(creation_key="ordinary").provider_instance is False

def test_workspace_creation_fixture_matches_additive_models_and_capability_floors() -> None:
    fixture = _fixture("fixtures/http/current/workspace-creation-generation-34.json")
    request = StartSessionRequest.model_validate(fixture["request"]["json"])
    assert request.creation_key == "logical-work"
    assert request.creation_prompt is None
    response = StartSessionResponse.model_validate(fixture["response"])
    assert response.creation == fixture["response"]["creation"]
    assert fixture["capability"]["workspace_creation"] == bridge_protocol.WORKSPACE_CREATION_PROTOCOL_VERSION
    assert fixture["capability"]["owner_qualified_acquisition"] == bridge_protocol.ACQUISITION_WORKSPACE_PROTOCOL_VERSION
    assert fixture["capability"]["native_bound_prompt"] == bridge_protocol.NATIVE_BOUND_PROMPT_PROTOCOL_VERSION


@pytest.mark.parametrize("generation", [35, 45])
def test_qualified_peer_contract_matches_current_fixture(generation: int) -> None:
    from agent_bridge.live_peer_address import LivePeerAddress
    from agent_bridge.remote_operations import REMOTE_PEER_REPLY_MIN_VERSION, REMOTE_RECEIPT_REPLY_MIN_VERSION
    from agent_bridge.routes.remote import RemoteLiveMessageRequest

    fixture = _fixture(f"fixtures/http/current/peer-replies-generation-{generation}.json")
    capability = fixture["capability"]
    assert capability["required_protocol_version"] == (
        bridge_protocol.QUALIFIED_LIVE_PEER_PROTOCOL_VERSION if generation == 35
        else bridge_protocol.LIVE_MESSAGE_RECEIPT_PROTOCOL_VERSION
    )
    assert capability["required_carrier_operation_version"] == (
        REMOTE_PEER_REPLY_MIN_VERSION if generation == 35 else REMOTE_RECEIPT_REPLY_MIN_VERSION
    )
    assert str(LivePeerAddress.parse(capability["address"])) == capability["address"]
    body = RemoteLiveMessageRequest.model_validate(fixture["request"]["json"])
    assert body.reply_to == capability["address"]
    assert body.wait and body.wait_timeout == 120
    assert body.timeout >= body.wait_timeout + 15


def test_live_registration_fixture_preserves_opt_in_wire_shape_and_default() -> None:
    from agent_bridge.cli_mode_models import RegisterLiveSessionRequest

    fixture = _fixture("fixtures/http/current/live-registration-generation-35.json")
    payload = fixture["request"]["json"]
    model = RegisterLiveSessionRequest.model_validate(payload)
    assert model.model_dump(mode="json", exclude_unset=True) == payload
    assert model.clear_targeting_metadata is True
    ordinary = RegisterLiveSessionRequest(session_id=payload["session_id"])
    assert ordinary.clear_targeting_metadata is fixture["compatibility"]["clear_targeting_metadata_default"]
    assert fixture["compatibility"]["ordinary_null_heartbeat_retains_metadata"] is True


@pytest.mark.parametrize("generation", [35, 36, 37, 38, 39, 40, 41, 42, 43, 44])
@pytest.mark.parametrize("owner", ["prompt_models", "routes-prompts"])
def test_native_bound_wire_is_preserved_at_later_generations(owner: str, generation: int) -> None:
    from agent_bridge.prompt_models import SubmitPromptRequest, SubmitPromptResponse

    previous = _fixture(f"fixtures/http/current/native-bound-extracted-{owner}-generation-33.json")
    current = _fixture(f"fixtures/http/current/native-bound-extracted-{owner}-generation-{generation}.json")
    assert current["request"] == previous["request"]
    assert current["response"] == previous["response"]
    assert current["capability"] == previous["capability"]
    assert current["health"]["protocol_version"] == generation
    assert current["health"]["protocol_version"] <= bridge_protocol.HTTP_PROTOCOL_VERSION
    assert SubmitPromptRequest.model_validate(current["request"]["json"]).model_dump(
        mode="json", exclude_unset=True,
    ) == current["request"]["json"]
    assert SubmitPromptResponse.model_validate(current["response"]).model_dump(
        mode="json",
    ) == current["response"]


def test_worktree_render_contract_declares_versioned_opt_in_and_retained_holder() -> None:
    from agent_bridge.routes.worktree_refresh import LIVE_WAIT_SECONDS

    fixture = _fixture("fixtures/http/current/worktree-render-generation-37.json")
    capability = fixture["capability"]
    assert capability["required_protocol_version"] == bridge_protocol.WORKTREE_RENDER_CACHE_PROTOCOL_VERSION
    assert capability["live_wall_wait_seconds"] == LIVE_WAIT_SECONDS
    assert capability["caller_expiry_releases_holder"] is False
    assert capability["legacy_cold_request_blocks"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("generation", [38, 39, 40, 41, 42, 43, 44])
async def test_remote_acp_route_matches_independent_expected_wire(
    monkeypatch: pytest.MonkeyPatch, generation: int,
) -> None:
    from agent_bridge import remote_acp_sessions
    from agent_bridge.session_status import SessionStatus

    fixture = _fixture(f"fixtures/http/current/remote-acp-models-generation-{generation}.json")
    observed: list[tuple[str, dict[str, object]]] = []

    async def connect(manager: object, name: str, **kwargs: object) -> SimpleNamespace:
        observed.append((name, kwargs))
        return SimpleNamespace(
            session_id="bridge-example", name="example-agent",
            status=SessionStatus.IDLE, caller_session_id=None,
            target=SimpleNamespace(type="remote-acp", caller_owner_ref=None),
        )

    monkeypatch.setattr(remote_acp_sessions, "connect_remote_session", connect)
    from contextlib import nullcontext

    manager = SimpleNamespace(is_draining=False, start_admission=nullcontext)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        session_manager=manager, resolver=None, ready=True,
    )))
    response = await start_session(
        StartSessionRequest.model_validate(fixture["request"]["json"]), cast(Request, request),
    )
    expected = {**fixture["response"], "protocol_version": bridge_protocol.HTTP_PROTOCOL_VERSION}
    actual = response.model_dump(mode="json", exclude_none=True)
    assert actual.pop("remote_relationship") == {"ownership": "unowned"}
    assert actual == expected
    assert observed == [("example-agent", {
        "cwd": "/workspace", "caller_id": None, "caller_session_id": None,
        "remote_session_id": "saved-example",
        "caller_owner_ref": None,
    })]


@pytest.mark.parametrize("generation", [38, 39, 40, 41, 42, 43, 44])
def test_remote_acp_clients_retain_native_request_identity(
    generation: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.client import BridgeClient, BridgeClientError

    fixture = _fixture(f"fixtures/http/current/remote-acp-models-generation-{generation}.json")
    assert fixture["capability"]["remote_acp"] == bridge_protocol.REMOTE_ACP_PROTOCOL_VERSION
    client = BridgeClient.__new__(BridgeClient)
    client._daemon_proto = (generation, 1)
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def request(*args: object, **kwargs: object) -> dict[str, object]:
        calls.append((args, kwargs))
        return {}

    monkeypatch.setattr(client, "_request", request)
    client.start_session(**fixture["request"]["json"])
    expected = {**fixture["client_requests"]["start"], "protocol_version": bridge_protocol.HTTP_PROTOCOL_VERSION}
    assert calls[-1][0][2] == expected
    client.answer_ask_user("bridge-example", **fixture["client_requests"]["form"])
    assert calls[-1][1]["body"] == fixture["client_requests"]["form"]
    client.answer_permission("bridge-example", **fixture["client_requests"]["permission"])
    assert calls[-1][1]["body"] == fixture["client_requests"]["permission"]
    calls.clear()
    client._daemon_proto = (37, 1)
    with pytest.raises(BridgeClientError) as refused:
        client.start_session(**fixture["request"]["json"])
    assert refused.value.status == fixture["capability"]["unsupported_status"]
    with pytest.raises(BridgeClientError) as refused:
        client.answer_ask_user("bridge-example", **fixture["client_requests"]["form"])
    assert refused.value.status == fixture["capability"]["unsupported_status"]
    assert calls == []


def test_retirement_recovery_capability_matches_current_fixture() -> None:
    fixture = _fixture("fixtures/http/current/acquisition-protocol.json")
    assert fixture["capability"]["required_protocol_version"] == (
        bridge_protocol.ACQUISITION_RETIREMENT_RECOVERY_PROTOCOL_VERSION
    )
    registry = _fixture("registry.json")
    contract = next(item for item in registry["contracts"] if item["id"] == "agent-bridge.http-wire")
    assert contract["capability_versions"]["acquisition_retirement_recovery"] == (
        bridge_protocol.ACQUISITION_RETIREMENT_RECOVERY_PROTOCOL_VERSION
    )


@pytest.mark.parametrize("generation", [30, 31, 32])
def test_historical_acquisition_fixture_retains_its_generation_and_floor(generation: int) -> None:
    fixture = _fixture(f"fixtures/http/previous-generation-{generation}/acquisition-protocol.json")
    assert fixture["captured_from"]["protocol_generation"] == generation
    assert fixture["response"]["protocol_version"] == generation
    assert fixture["capability"]["required_protocol_version"] == generation


def test_current_workspace_fixture_preserves_original_creation_floor() -> None:
    fixture = _fixture("fixtures/http/current/workspace-creation-generation-39.json")
    assert fixture["capability"]["required_protocol_version"] == bridge_protocol.WORKSPACE_CREATION_PROTOCOL_VERSION


def test_live_message_receipt_generation_and_typed_fixture() -> None:
    from agent_bridge.live_message_models import SendMessageRequest, SendMessageResult

    fixture = _fixture("fixtures/http/current/live-message-receipt.json")
    assert fixture["capability"]["required_protocol_version"] == (
        bridge_protocol.LIVE_MESSAGE_RECEIPT_PROTOCOL_VERSION
    )
    registry = _fixture("registry.json")
    contract = next(item for item in registry["contracts"] if item["id"] == "agent-bridge.http-wire")
    assert contract["capability_versions"]["live_message_receipt"] == (
        bridge_protocol.LIVE_MESSAGE_RECEIPT_PROTOCOL_VERSION
    )
    assert SendMessageRequest.model_validate(fixture["request"]).model_dump() == fixture["accepted_model"]
    assert SendMessageResult.model_validate(fixture["response"]).model_dump() == fixture["response"]


def test_http_protocol_constant_fixture_matches_production() -> None:
    fixture = _fixture("fixtures/http/current/protocol-constants.json")
    assert fixture["declared_range"] == {
        "minimum": bridge_protocol.HTTP_PROTOCOL_MIN_SUPPORTED,
        "current": fixture["captured_from"]["protocol_generation"],
    }
    assert fixture["capability_versions"] == {
        "relay_interrupt": bridge_protocol.RELAY_INTERRUPT_PROTOCOL_VERSION,
        "failed_acp_handshake": (
            bridge_protocol.FAILED_ACP_HANDSHAKE_PROTOCOL_VERSION
        ),
        "container_recreate": bridge_protocol.CONTAINER_RECREATE_PROTOCOL_VERSION,
        "machine_metadata": bridge_protocol.MACHINE_METADATA_PROTOCOL_VERSION,
        "result_snapshot": bridge_protocol.RESULT_SNAPSHOT_PROTOCOL_VERSION,
        "represented_result_snapshot": (
            bridge_protocol.REPRESENTED_RESULT_SNAPSHOT_PROTOCOL_VERSION
        ),
        "provider_target_refresh": (
            bridge_protocol.PROVIDER_TARGET_REFRESH_PROTOCOL_VERSION
        ),
        "at_rest_projection": bridge_protocol.AT_REST_PROJECTION_PROTOCOL_VERSION,
        "attention_wait": bridge_protocol.ATTENTION_WAIT_PROTOCOL_VERSION,
        "remote_operations": bridge_protocol.REMOTE_OPERATIONS_PROTOCOL_VERSION,
        "conditional_idle_end": (
            bridge_protocol.CONDITIONAL_IDLE_END_PROTOCOL_VERSION
        ),
        "remote_event_multiplex": (
            bridge_protocol.REMOTE_EVENT_MULTIPLEX_PROTOCOL_VERSION
        ),
        "remote_commands": bridge_protocol.REMOTE_COMMANDS_PROTOCOL_VERSION,
        "dispatch_task_session": (
            bridge_protocol.DISPATCH_TASK_SESSION_PROTOCOL_VERSION
        ),
        "bare_session_transcript": (
            bridge_protocol.BARE_SESSION_TRANSCRIPT_PROTOCOL_VERSION
        ),
        "remote_session_copilot_args": (
            bridge_protocol.REMOTE_SESSION_COPILOT_ARGS_PROTOCOL_VERSION
        ),
        "live_session_mode": bridge_protocol.LIVE_SESSION_MODE_PROTOCOL_VERSION,
        "cli_mode_unclaimed_release": (
            bridge_protocol.CLI_MODE_UNCLAIMED_RELEASE_PROTOCOL_VERSION
        ),
        "live_session_alias": bridge_protocol.LIVE_SESSION_ALIAS_PROTOCOL_VERSION,
        "agent_roster_cache": bridge_protocol.AGENT_ROSTER_CACHE_PROTOCOL_VERSION,
        "events_before_paging": (
            bridge_protocol.EVENTS_BEFORE_PAGING_PROTOCOL_VERSION
        ),
        "caller_session_id": bridge_protocol.CALLER_SESSION_ID_PROTOCOL_VERSION,
        "cooperative_stop": bridge_protocol.COOPERATIVE_STOP_PROTOCOL_VERSION,
        "codespace_launch_policy": bridge_protocol.CODESPACE_LAUNCH_POLICY_PROTOCOL_VERSION,
        "target_preferences": bridge_protocol.TARGET_PREFERENCES_PROTOCOL_VERSION,
        "strict_resume": bridge_protocol.STRICT_RESUME_PROTOCOL_VERSION,
        "current_attention": bridge_protocol.CURRENT_ATTENTION_PROTOCOL_VERSION,
    }


def test_health_fixture_matches_route_serialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _fixture("fixtures/http/current/health.json")
    expected = fixture["response"]["json"]

    class CarrierManager:
        def carrier_diagnostics(self) -> dict[str, Any]:
            return cast(dict[str, Any], expected["ssh_carriers"])

    monkeypatch.setattr(health_route, "__version__", expected["version"])
    monkeypatch.setattr(health_route, "get_default_manager", CarrierManager)
    # slot_descriptor reads the routing table via config_dir() -- point it at
    # an empty directory so the fixture's "slot" value is deterministic
    # (no routing table anywhere -> role "unknown", active/previous None)
    # rather than depending on whatever real ~/.agent-bridge happens to hold
    # on the machine running the test.
    monkeypatch.setattr(health_route, "config_dir", lambda: tmp_path / "no-routing")
    writer = {"installation_root": None, "runtime_generation": None}
    monkeypatch.setattr(health_route, "observe_worktree_writer", lambda: dict(writer))
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                ready=False,
                topology_ready=False,
                credential_relay_ready=False,
            )
        )
    )
    actual = asyncio.run(health_route.health(cast(Request, request)))
    assert type(actual["protocol_version"]) is int
    assert type(actual["min_protocol_version"]) is int
    from process_telemetry.command_config import supports

    (tmp_path / "consumer-telemetry-contract.json").write_text(
        json.dumps(actual["consumer_telemetry_contract"]), encoding="utf-8",
    )
    assert supports(tmp_path)
    capabilities = actual.pop("capabilities")
    assert all(type(version) is int for version in capabilities.values())
    assert capabilities == {
        "repository_agent_hosting": 1,
        "native_send_receipt": 1,
        "native_send_no_resume": 1,
        "live_keyed_receipt": 1,
        "live_exact_notify": 1,
        "bridge-session-observations-v1": 1,
        "bridge-session-observation-history-v1": 1,
        "bridge-session-current-requests-v1": 1,
        "bridge-owner-membership-v1": 1,
        "bridge-session-tool-statistics-v1": 1,
        "portable_mux": 1,
        "readonly_plugin_controls": 1,
        "portable_inbox": 1,
        "worktree_record_delegation": 1,
        "retained_acquisition_worktree_writer": 1,
        "retained_acquisition_writer_inspection": 1,
        "retained_workspace_creation_writer": 1,
        "retained_workspace_creation_writer_resume": 1,
        "retained_workspace_creation_writer_inspection": 1,
        "retained_native_session_recovery": 1,
        "live_question_answers": 1,
        "live_delivery_observation": 1,
        "mux_question_answers": 1,
        "host_status_feed": 1,
        "native_send_settlement": 1,
        "durable_managed_messages": 1,
        "state_gated_send_resume": 1,
        "retained_native_metadata_adoption": 1,
        "retained_worktree_resume": 1,
        "retained_keyed_native_admission": 1,
        "target_inventory": 1,
        "potential_targets": 1,
        "bridge_inventory": 3,
        "bridge_activity": 1,
        "bridge_archive": 1,
        "bridge_fleet": 1,
        "live_exact_send": 1,
        "result_native_identity": 1,
        "remote_native_result": 1,
        "remote_native_prompt": 1,
        "remote_exact_live_prompt": 1,
        "remote_acp_interactive": 1,
        "worktree_metadata_hydration": 2,
        "worktree_exact_resume": 1,
        "managed_exact_stop_reader": 1,
        "managed_exact_end": 1,
        "live_exact_end": 1,
        "live_exact_stop": 1,
        "guarded_placement_admission": 1,
        "dispatch_acp_session_origin": 1,
        "dispatch_cli_session_origin": 1,
        "compatible_native_inbox": 1,
        "durable_live_inbox": 1,
        "retained_delivery_reattempt": 1,
        "retained_inbox_long_poll": 1,
        "native_consumption_inbox": 1,
        "versioned_messages": 1,
        "quiescent_stop": 1,
        "resume_preferences": 1,
        "live_message_inspection": 1,
        "subtree_targeting": 1,
    }
    expected["protocol_version"] = bridge_protocol.HTTP_PROTOCOL_VERSION
    expected["drain_contract"] = _fixture("inputs/http47/negotiated-drain.json")["advertised"]["drain_contract"]
    expected["worktree_record_writer"] = writer
    expected["host_status"] = {"availability": "unavailable", "reason": "runtime_unavailable"}
    expected["auto_adopt"] = {
        "enabled": False,
        "state": "disabled",
        "target_version": None,
        "attempt_count": 0,
        "last_attempt_at": None,
        "last_outcome": None,
        "last_reason": "disabled",
        "next_attempt_at": None,
        "last_completed": None,
    }
    expected["inventory_health"] = {
        "status": "degraded",
        "observed_session_host_count": 0,
        "unattributed_host_count": 0,
        "standalone_session_host": {"availability": "unknown", "reason": "not_yet_observed"},
        "diagnostics": ["standalone_session_host:not_yet_observed"],
    }
    expected["consumer_telemetry_contract"] = {
        "schema_version": 1,
        "contract": "consumer-telemetry-command",
        "versions": [1],
        "transports": ["command-jsonl-v1"],
        "source_schemas": ["bridge.lifecycle.v1"],
    }
    # "slot"."pid" is this test process's real pid (slot_descriptor calls
    # os.getpid() directly) -- not fixture-comparable byte-for-byte. Verify it
    # separately, then compare the rest of "slot" (and the whole body) exactly.
    actual_slot = actual.pop("slot")
    expected_slot = expected.pop("slot")
    assert type(actual_slot["pid"]) is int
    assert json.dumps(actual_slot, sort_keys=True) == json.dumps(
        {**expected_slot, "pid": actual_slot["pid"]}, sort_keys=True,
    )
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


@pytest.mark.parametrize(
    ("relative", "version", "generation"),
    [
        (
            "fixtures/http/previous-generation-11/health.json",
            "0.4.0-dev429",
            11,
        ),
        (
            "fixtures/http/previous-generation-9/health.json",
            "0.4.0-dev423",
            9,
        ),
        (
            "fixtures/http/prior-runtime-dev424/health.json",
            "0.4.0-dev424",
            10,
        ),
    ],
)
def test_historical_health_fixture_preserves_complete_route_shape(
    relative: str,
    version: str,
    generation: int,
) -> None:
    current = _fixture("fixtures/http/current/health.json")["response"]["json"]
    expected = dict(current)
    expected["version"] = version
    expected["protocol_version"] = generation
    historical = _fixture(relative)["response"]["json"]
    assert historical == expected


def test_session_create_request_fixture_proves_unknown_field_tolerance() -> None:
    fixture = _fixture("fixtures/http/current/session-create-request.json")
    request = StartSessionRequest.model_validate(fixture["request"])
    expected = {
        **fixture["accepted_model"], "creation_key": None, "creation_prompt": None,
        "provider_instance": False, "remote_session_id": None, "no_pair": False,
        "worktree_writer": None, "preference_source": None, "context": None,
        "anchor_break_glass": None, "anchor_direct": False, "dispatch_origin": None,
        "subdir": None, "plugin_policy": None,
    }
    assert json.dumps(request.model_dump(mode="json"), sort_keys=True) == json.dumps(
        expected, sort_keys=True,
    )
    assert "future_option" not in request.model_fields_set


def test_session_create_response_fixture_matches_model() -> None:
    fixture = _fixture("fixtures/http/current/session-create-response.json")
    expected = fixture["response"]["json"]
    response = StartSessionResponse(
        session_id=expected["session_id"],
        name=expected["name"],
        status=expected["status"],
        protocol_version=expected["protocol_version"],
    )
    assert response.model_dump(mode="json") == {
        **expected, "creation": None, "remote_relationship": None,
        "subdir": None, "effective_cwd": None, "plugin_policy": None,
    }


@pytest.mark.asyncio
async def test_agents_list_response_fixture_matches_route_serialization() -> None:
    """The ``agent-roster-cache`` capability (generation 22): with a
    resolver present (topology ready, no empty roster yet scanned/cached),
    ``GET /api/v1/agents`` must produce exactly the registered empty-roster
    shape -- the same default, non-``require_complete`` response shape
    every pre-3b caller already relies on. (A *resolver-absent* daemon is a
    distinct, even more degenerate case -- see
    ``test_list_agents_no_resolver_returns_pre_3b_bare_shape`` in
    ``test_routes.py`` -- covered separately, not by this fixture.)"""
    from agent_bridge.agent_registry import AgentResolver
    from agent_bridge.routes.agents import list_agents

    fixture = _fixture("fixtures/http/current/agents-list-response.json")
    expected = fixture["response"]["json"]
    resolver = AgentResolver({}, {})
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                resolver=resolver, topology_ready=True, agent_roster_cache=None,
            ),
        ),
    )
    actual = await list_agents(cast(Request, request))
    assert actual == expected


def test_representative_error_fixture_matches_route() -> None:
    from contextlib import nullcontext

    fixture = _fixture("fixtures/http/current/representative-error.json")
    request = SimpleNamespace(
        url=SimpleNamespace(path="/api/v1/sessions"),
        app=SimpleNamespace(
            state=SimpleNamespace(
                ready=False,
                session_manager=SimpleNamespace(start_admission=nullcontext),
            )
        )
    )
    with pytest.raises(HTTPException) as raised:
        asyncio.run(
            start_session(
                StartSessionRequest(agent="example-agent"),
                cast(Request, request),
            )
        )
    assert raised.value.status_code == fixture["response"]["status_code"]
    assert {"detail": raised.value.detail} == fixture["response"]["json"]


def _historical_protocol(commit: str) -> types.ModuleType:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in _GIT_ENV_NAMES
        and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    environment["GIT_NO_LAZY_FETCH"] = "1"
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    command = ["git", "-c", f"safe.directory={REPO}", "-C", str(REPO)]
    options: _GitOptions = {
        "check": False, "capture_output": True, "text": True, "env": environment,
        "timeout": 10, "creationflags": _GIT_CREATION_FLAGS,
    }
    available = subprocess.run(
        [*command, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"], **options,
    )
    if available.returncode == 1:
        frozen = _fixture("fixtures/session-host/prior-runtime-dev150/protocol-source.json")
        captured = frozen["captured_from"]
        assert captured["commit"] == commit
        assert captured["source_path"] == SESSION_HOST_PROTOCOL_PATH
        historical_source = frozen["source_text"]
        raw = historical_source.encode("utf-8")
        assert hashlib.sha256(raw).hexdigest() == captured["source_sha256"]
        assert hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest() == captured["source_git_blob"]
    else:
        available.check_returncode()
        result = subprocess.run(
            [*command, "show", f"{commit}:{SESSION_HOST_PROTOCOL_PATH}"], **options,
        )
        result.check_returncode()
        historical_source = result.stdout
    module_name = f"_agent_bridge_protocol_{commit[:12]}"
    module = types.ModuleType(module_name)
    sys.modules[module_name] = module
    exec(compile(historical_source, f"{commit}:{SESSION_HOST_PROTOCOL_PATH}", "exec"), module.__dict__)
    return module


def test_historical_protocol_without_commit_uses_hash_verified_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a[0], 1, "", "",
    ))
    captured = _fixture("fixtures/session-host/prior-runtime-dev150/protocol-source.json")
    protocol = _historical_protocol(captured["captured_from"]["commit"])
    assert protocol.PROTOCOL_VERSION == 1


def test_historical_protocol_rejects_corrupted_frozen_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a[0], 1, "", "",
    ))
    captured = _fixture("fixtures/session-host/prior-runtime-dev150/protocol-source.json")
    captured["source_text"] += "\n"
    monkeypatch.setattr(sys.modules[__name__], "_fixture", lambda _: captured)
    with pytest.raises(AssertionError):
        _historical_protocol(captured["captured_from"]["commit"])


def test_historical_protocol_preserves_unrelated_git_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(
        a[0], 128, "", "fatal: failed to read repository",
    ))
    with pytest.raises(subprocess.CalledProcessError):
        _historical_protocol("4ed08dcdd0e72377b95a67d6bd22aec819bf7fec")


def test_available_historical_commit_with_missing_source_never_uses_frozen_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def git(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            command, 0 if "rev-parse" in command else 128, "",
            "" if "rev-parse" in command else "fatal: path missing from existing commit",
        )

    monkeypatch.setattr(subprocess, "run", git)
    with pytest.raises(subprocess.CalledProcessError):
        _historical_protocol("4ed08dcdd0e72377b95a67d6bd22aec819bf7fec")


@pytest.fixture
def empty_protocol_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    environment = {
        key: value for key, value in os.environ.items()
        if key not in _GIT_ENV_NAMES
        and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment["GIT_CONFIG_GLOBAL"] = os.devnull
    command = ["git", "-c", "core.hooksPath=" + os.devnull, "-C", str(tmp_path)]
    options: _GitOptions = {
        "check": True, "capture_output": True, "text": True, "env": environment,
        "timeout": 10, "creationflags": _GIT_CREATION_FLAGS,
    }
    subprocess.run([*command, "init", "--quiet"], **options)
    subprocess.run([
        *command, "-c", "user.name=Contract Fixture",
        "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "--quiet", "--allow-empty",
        "-m", "Empty historical protocol fixture",
    ], **options)
    commit = subprocess.run([*command, "rev-parse", "HEAD"], **options).stdout.strip()
    monkeypatch.setattr(sys.modules[__name__], "REPO", tmp_path)
    return commit


@pytest.mark.parametrize("corrupt", [False, True])
def test_real_absent_historical_commit_verifies_frozen_source(
    empty_protocol_repository: str, monkeypatch: pytest.MonkeyPatch, corrupt: bool,
) -> None:
    captured = _fixture("fixtures/session-host/prior-runtime-dev150/protocol-source.json")
    commit = captured["captured_from"]["commit"]
    assert commit != empty_protocol_repository
    if corrupt:
        captured["source_text"] += "\n"
        monkeypatch.setattr(sys.modules[__name__], "_fixture", lambda _: captured)
        with pytest.raises(AssertionError):
            _historical_protocol(commit)
    else:
        protocol = _historical_protocol(commit)
        assert protocol.PROTOCOL_VERSION == 1


def test_real_existing_commit_without_source_refuses_frozen_fallback(
    empty_protocol_repository: str,
) -> None:
    with pytest.raises(subprocess.CalledProcessError) as raised:
        _historical_protocol(empty_protocol_repository)
    assert raised.value.returncode == 128
    assert "show" in raised.value.cmd


def _message_frames(protocol: types.ModuleType) -> dict[str, dict[str, str]]:
    u32 = struct.Struct(">I")
    messages = {
        "attach": (
            protocol.MsgType.ATTACH,
            protocol.pack_attach(7, b"nonce"),
        ),
        "ack": (protocol.MsgType.ACK, protocol.pack_u64(7)),
        "write": (protocol.MsgType.WRITE, b'{"jsonrpc":"2.0"}\n'),
        "terminate": (protocol.MsgType.TERMINATE, b""),
        "status": (protocol.MsgType.STATUS, protocol.pack_flag(True)),
        "detach": (protocol.MsgType.DETACH, protocol.pack_flag(False)),
        "hello": (
            protocol.MsgType.HELLO,
            protocol.pack_u64(11) + protocol.pack_u64(4242),
        ),
        "frame": (
            protocol.MsgType.FRAME,
            protocol.pack_frame(12, b'{"type":"result"}\n'),
        ),
        "liveness": (
            protocol.MsgType.LIVENESS,
            protocol.pack_liveness(False, 7),
        ),
        "unknown": (None, b"future"),
    }
    if hasattr(protocol.MsgType, "ATTACH_PRIVATE"):
        messages["attach_private"] = (
            protocol.MsgType.ATTACH_PRIVATE, b"synthetic-native-ticket",
        )
    result = {}
    for name, (message_type, payload) in messages.items():
        type_bytes = message_type.value if message_type is not None else b"Z"
        frame = (
            protocol.encode(message_type, payload)
            if message_type is not None
            else u32.pack(1 + len(payload)) + type_bytes + payload
        )
        result[name] = {
            "type_base64": base64.b64encode(type_bytes).decode("ascii"),
            "payload_base64": base64.b64encode(payload).decode("ascii"),
            "frame_base64": base64.b64encode(frame).decode("ascii"),
        }
    return result


@pytest.mark.parametrize(
    ("relative", "historical_commit"),
    [
        ("fixtures/session-host/current/messages.json", None),
        (
            "fixtures/session-host/prior-runtime-dev150/messages.json",
            "4ed08dcdd0e72377b95a67d6bd22aec819bf7fec",
        ),
    ],
)
def test_session_host_fixture_matches_generation_one(
    relative: str,
    historical_commit: str | None,
) -> None:
    fixture = _fixture(relative)
    protocol = (
        _historical_protocol(historical_commit)
        if historical_commit is not None
        else host_protocol
    )
    assert fixture["captured_from"]["protocol_generation"] == (
        protocol.PROTOCOL_VERSION
    )
    assert fixture["messages"] == _message_frames(protocol)


def test_bridge_session_host_compatibility_exports_resolve_to_driver() -> None:
    from agent_bridge import session_host

    assert session_host.protocol is host_protocol
    for compatibility_export, driver_export in (
        (session_host.MsgType, host_protocol.MsgType),
        (session_host.ProtocolError, host_protocol.ProtocolError),
        (session_host.pack_frame, host_protocol.pack_frame),
        (session_host.pack_liveness, host_protocol.pack_liveness),
        (session_host.pack_u64, host_protocol.pack_u64),
        (session_host.read_message, host_protocol.read_message),
        (session_host.unpack_frame, host_protocol.unpack_frame),
        (session_host.unpack_liveness, host_protocol.unpack_liveness),
        (session_host.unpack_u64, host_protocol.unpack_u64),
        (session_host.write_message, host_protocol.write_message),
    ):
        assert compatibility_export is driver_export


def test_session_host_version_mux_fixture_matches_production() -> None:
    from agent_bridge.session_host import version_mux

    fixture = _fixture("fixtures/session-host/current/version-mux.json")
    assert fixture["supported_protocol_versions"] == sorted(
        version_mux.SUPPORTED_PROTOCOL_VERSIONS
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "relative",
    [
        "fixtures/session-host/current/messages.json",
        "fixtures/session-host/prior-runtime-dev150/messages.json",
    ],
)
async def test_session_host_fixture_frames_decode(relative: str) -> None:
    fixture = _fixture(relative)
    for name, encoded_message in fixture["messages"].items():
        reader = asyncio.StreamReader()
        reader.feed_data(base64.b64decode(encoded_message["frame_base64"]))
        reader.feed_eof()
        message = await host_protocol.read_message(reader)
        assert message is not None
        message_type, payload = message
        if name == "unknown":
            assert message_type is None
        else:
            assert message_type is host_protocol.MsgType[name.upper()]
        assert payload == base64.b64decode(encoded_message["payload_base64"])
