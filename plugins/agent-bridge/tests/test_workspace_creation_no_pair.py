"""Regressions for carrying ``no_pair`` through keyed workspace creation."""

from __future__ import annotations

from argparse import Namespace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from agent_bridge import (
    protocol,
    remote_acp_sessions,
    workspace_creation,
    workspace_creation_cli,
)
from agent_bridge.acquisition_contract import AcquisitionRefused
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.session_start_models import StartSessionRequest
from test_workspace_creation import creation_rig as _creation_rig, rig as _rig

rig = _rig
creation_rig = _creation_rig

pytestmark = pytest.mark.contract("agent_bridge.workspace_creation")


def test_protocol_version_advertises_keyed_workspace_no_pair() -> None:
    assert protocol.KEYED_WORKSPACE_NO_PAIR_PROTOCOL_VERSION == 53
    assert protocol.HTTP_PROTOCOL_VERSION >= protocol.KEYED_WORKSPACE_NO_PAIR_PROTOCOL_VERSION


def test_start_session_request_validates_no_pair_exclusivity() -> None:
    valid = StartSessionRequest(agent="local", creation_key="k-1", no_pair=True)
    assert valid.no_pair is True
    assert remote_acp_sessions.has_local_launch_options(valid) is True

    invalid_cases: list[dict[str, Any]] = [
        {"agent": "local", "no_pair": True},
        {"agent": "local", "creation_key": "k-1", "no_pair": True, "provider_instance": True},
        {"agent": "local", "creation_key": "k-1", "no_pair": True, "worktree_id": "wt-1"},
        {"agent": "local", "creation_key": "k-1", "no_pair": True, "target_dir": "/tmp/dir"},
        {"agent": "local", "creation_key": "k-1", "no_pair": True, "remote_session_id": "r-1"},
        {
            "agent": "local",
            "creation_key": "k-1",
            "no_pair": True,
            "anchor_direct": True,
            "anchor_break_glass": "direct-anchor",
        },
    ]
    for kwargs in invalid_cases:
        with pytest.raises(ValidationError):
            StartSessionRequest(**kwargs)


def test_creation_fact_options_omits_default_false_and_retains_true() -> None:
    assert workspace_creation.creation_fact_options({"no_pair": False}) == {}
    assert workspace_creation.creation_fact_options({}) == {}
    assert workspace_creation.creation_fact_options({"no_pair": True}) == {"no_pair": True}


@pytest.mark.asyncio
async def test_fresh_creation_exact_replay_and_conflicting_replay_with_no_pair(
    creation_rig: Any,
) -> None:
    r = creation_rig
    session, receipt = await workspace_creation.start(
        r.manager, r.target, key="no-pair-key", prompt="Run headless", no_pair=True,
    )
    assert receipt["status"] == "complete"
    assert receipt["replayed"] is False
    create_calls = [args for args, _project in r.calls if args[0] == "create"]
    assert len(create_calls) == 1
    assert "--no-pair" in create_calls[0]

    # Exact-key replay with matching no_pair=True reuses the original allocation.
    replayed_session, replayed_receipt = await workspace_creation.start(
        r.manager, r.target, key="no-pair-key", prompt="Run headless", no_pair=True,
    )
    assert replayed_session.session_id == session.session_id
    assert replayed_receipt["replayed"] is True
    assert len([args for args, _project in r.calls if args[0] == "create"]) == 1

    # Conflicting replay dropping no_pair fails closed without re-allocating.
    with pytest.raises(AcquisitionRefused) as conflict:
        await workspace_creation.start(
            r.manager, r.target, key="no-pair-key", prompt="Run headless", no_pair=False,
        )
    assert conflict.value.code == "creation_conflict"
    assert len([args for args, _project in r.calls if args[0] == "create"]) == 1


@pytest.mark.asyncio
async def test_conflicting_replay_enabling_no_pair_on_paired_key_is_rejected(
    creation_rig: Any,
) -> None:
    r = creation_rig
    await workspace_creation.start(
        r.manager, r.target, key="paired-key", prompt="Run paired", no_pair=False,
    )
    create_calls = [args for args, _project in r.calls if args[0] == "create"]
    assert len(create_calls) == 1
    assert "--no-pair" not in create_calls[0]

    with pytest.raises(AcquisitionRefused) as conflict:
        await workspace_creation.start(
            r.manager, r.target, key="paired-key", prompt="Run paired", no_pair=True,
        )
    assert conflict.value.code == "creation_conflict"
    assert len([args for args, _project in r.calls if args[0] == "create"]) == 1


@pytest.mark.asyncio
async def test_start_request_rejects_no_pair_conflicts_across_core_v2_boundary(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    r = creation_rig
    monkeypatch.setattr(r.manager, "core_v2_enabled", True, raising=False)
    v2_start = AsyncMock(side_effect=AssertionError("core_v2 must not handle no_pair allocation"))
    monkeypatch.setattr(r.manager, "start_keyed_v2_session", v2_start, raising=False)
    monkeypatch.setattr(r.manager, "has_core_v2_create_key", lambda key: key == "v2-key", raising=False)

    # Fresh no_pair=True bypasses core_v2 and allocates with --no-pair.
    req = StartSessionRequest(
        agent="local", creation_key="legacy-no-pair", creation_prompt="Go", no_pair=True,
    )
    resp = await workspace_creation.start_request(
        req, r.manager, r.target, agent_name="local", env={}, source="caller-settings",
    )
    assert resp is not None
    assert "--no-pair" in [args for args, _p in r.calls if args[0] == "create"][0]
    assert v2_start.await_count == 0

    # Retrying that key with no_pair=False must still hit workspace_creation and 409, not core_v2.
    flip_off = StartSessionRequest(
        agent="local", creation_key="legacy-no-pair", creation_prompt="Go", no_pair=False,
    )
    with pytest.raises(HTTPException) as exc:
        await workspace_creation.start_request(
            flip_off, r.manager, r.target, agent_name="local", env={}, source="caller-settings",
        )
    assert exc.value.status_code == 409
    assert v2_start.await_count == 0

    # Retrying an existing core_v2 key with no_pair=True must also 409.
    flip_on = StartSessionRequest(
        agent="local", creation_key="v2-key", creation_prompt="Go", no_pair=True,
    )
    with pytest.raises(HTTPException) as exc2:
        await workspace_creation.start_request(
            flip_on, r.manager, r.target, agent_name="local", env={}, source="caller-settings",
        )
    assert exc2.value.status_code == 409
    assert v2_start.await_count == 0


def test_client_gates_no_pair_on_protocol_v53(monkeypatch: pytest.MonkeyPatch) -> None:
    client = BridgeClient("http://127.0.0.1:1", token="tok")
    sent: list[tuple[str, str, dict[str, Any]]] = []
    daemon_version = [52]

    def fake_request(
        method: str, path: str, body: dict[str, Any] | None = None, **_kw: Any,
    ) -> dict[str, Any]:
        if method == "GET" and path == "/health":
            return {"protocol_version": daemon_version[0], "min_protocol_version": 1, "capabilities": {}}
        sent.append((method, path, dict(body or {})))
        return {"session_id": "s-1", "creation": {"status": "complete"}}

    monkeypatch.setattr(client, "_request", fake_request)

    # Older v52 daemon: fail closed with 426 before sending POST.
    with pytest.raises(BridgeClientError) as refused:
        client.start_session(agent="local", creation_key="k-1", no_pair=True)
    assert refused.value.status == 426
    assert sent == []

    # v53 daemon: sends no_pair=True on /api/v1/sessions/workspace-creations.
    daemon_version[0] = 53
    client._daemon_proto = None
    client.start_session(agent="local", creation_key="k-1", no_pair=True)
    assert len(sent) == 1
    assert sent[0][1] == "/api/v1/sessions/workspace-creations"
    assert sent[0][2]["no_pair"] is True


def test_client_no_pair_rechecks_protocol_v53_after_503_draining_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import client_read_budget

    endpoints = iter(["http://127.0.0.1:5300", "http://127.0.0.1:5200"])
    client = BridgeClient(next(endpoints), token="tok")
    client._connect_grace = 5.0
    monkeypatch.setattr(client, "_reresolve", lambda: next(endpoints, None))
    monkeypatch.setattr(client_read_budget, "pause", lambda _seconds: None)

    posts: list[tuple[str, str, dict[str, Any]]] = []

    def fake_request(
        method: str, path: str, body: dict[str, Any] | None = None, **kwargs: Any,
    ) -> dict[str, Any]:
        endpoint = str(kwargs.get("_endpoint") or client._base)
        if method == "GET" and path == "/health":
            if endpoint.endswith(":5300"):
                return {
                    "protocol_version": 53,
                    "min_protocol_version": 1,
                    "capabilities": {"subtree_targeting": 1},
                }
            return {
                "protocol_version": 52,
                "min_protocol_version": 1,
                "capabilities": {"subtree_targeting": 1},
            }
        posts.append((endpoint, path, dict(body or {})))
        raise BridgeClientError(503, "daemon draining")

    monkeypatch.setattr(client, "_request", fake_request)
    with pytest.raises(BridgeClientError) as refused:
        client.start_session(
            agent="local", creation_key="k-retry", no_pair=True, subdir="apps/example",
        )
    assert refused.value.status == 426
    assert len(posts) == 1
    assert posts[0][0].endswith(":5300")
    assert posts[0][2]["no_pair"] is True
    assert posts[0][2]["subdir"] == "apps/example"


def test_cli_validate_arguments_rejects_invalid_no_pair_combinations() -> None:
    for overrides in (
        {"no_pair": True, "creation_key": None},
        {"no_pair": True, "creation_key": "k-1", "cli": True},
        {"no_pair": True, "creation_key": "k-1", "provider_instance": True},
        {"no_pair": True, "creation_key": "k-1", "worktree_id": "wt-1"},
        {"no_pair": True, "creation_key": "k-1", "target_dir": "/tmp/x"},
        {"no_pair": True, "creation_key": "k-1", "anchor": True},
    ):
        args = Namespace(target="local", **overrides)
        with pytest.raises(SystemExit) as exited:
            workspace_creation_cli.validate_arguments(args)
        assert exited.value.code == 2

    valid = Namespace(target="local", creation_key="k-1", no_pair=True)
    assert workspace_creation_cli.validate_arguments(valid) is None


@pytest.mark.asyncio
async def test_creation_allocation_forwards_no_pair_flag(
    creation_rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    import os
    from zdd.diagnostics import process_start_time
    from agent_bridge.creation_allocation import CreationFrontend
    from agent_bridge.runtime_custody import RuntimeCustodyError, RuntimeProducer
    from test_runtime_custody import installation

    r = creation_rig
    base_cmd = workspace_creation.worktree_command

    async def cmd_with_hook(
        args: list[str], project: str | None, *, before_spawn: Any = None,
    ) -> dict[str, Any]:
        if callable(before_spawn):
            before_spawn()
        result_obj: dict[str, Any] = await base_cmd(args, project)
        return result_obj

    monkeypatch.setattr(workspace_creation, "worktree_command", cmd_with_hook)
    owner = installation(r.db)
    epoch = r.db.initialize_runtime_epoch(owner)
    pid = os.getpid()
    started = process_start_time(pid)
    assert isinstance(started, str) and started
    producer = RuntimeProducer("frontend-a", pid, started)
    admission = r.db.enroll_runtime_producer(owner, epoch.epoch, producer)
    frontend = CreationFrontend.capture(r.manager, owner, admission)
    target = r.target
    import json
    result = await frontend.allocate(target, key="alloc-no-pair", no_pair=True)
    assert json.loads(result["worktree_json"])["id"] == "worktree-a"
    create_calls = [args for args, _project in r.calls if args[0] == "create"]
    assert len(create_calls) == 1
    assert "--no-pair" in create_calls[0]

    # Conflicting replay through CreationFrontend changing no_pair must fail closed.
    with pytest.raises(RuntimeCustodyError, match="original admission and facts"):
        await frontend.allocate(target, key="alloc-no-pair", no_pair=False)
    assert len([args for args, _project in r.calls if args[0] == "create"]) == 1
