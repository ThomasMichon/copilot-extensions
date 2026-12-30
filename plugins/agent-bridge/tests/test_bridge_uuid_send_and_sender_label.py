"""Bare-UUID send resolution, sender-label fallback, and custody preservation (#17698)."""

from __future__ import annotations

import argparse
import importlib
import json
import shutil
import socket
import subprocess
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent_bridge import __main__ as cli
from agent_bridge import caller_project as caller_context
from agent_bridge import session_targeting_cli
from agent_bridge.bridge_inventory import BridgeSelectionError
from agent_bridge.bridge_uuid_resolution import (
    is_bare_uuid,
    resolve_uuid_inventory,
    resolve_uuid_observations,
    row_matches_uuid,
)
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION
from agent_bridge.remote_live_prompt import ExactLivePromptBody
from agent_bridge.remote_operations import validate_caller_id
from agent_bridge.worktree_head import HeadInfo
from agent_bridge.worktree_native_resume import router as resume_router

api = importlib.import_module("tests.test_live_message_receipts").api

UUID_A = "00000000-0000-4000-8000-000000000001"
UUID_B = "00000000-0000-4000-8000-000000000002"


def _row(
    session_id: str,
    *,
    host: str | None = None,
    machine: str = "host-a",
    project: str = "proj-a",
    worktree_id: str = "wt-1",
    directory: str = "/work/wt-1",
    status: str = "running",
    registered: bool = True,
    managed_id: str | None = None,
    control_reason: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "handle": worktree_id,
        "worktree_id": worktree_id,
        "session_id": session_id,
        "managed_session_id": managed_id,
        "registered_session_id": session_id if registered and not managed_id else None,
        "retained_managed_session_id": None,
        "observed_session_ids": [session_id],
        "identity_aliases": [managed_id] if managed_id else [],
        "project": project,
        "machine": machine,
        "namespace": "local",
        "directory": directory,
        "status": status,
        "live": status == "running",
        "control": "registered" if (registered or managed_id) else "unavailable",
        "control_reason": control_reason,
    }
    if host:
        row["route"] = {"host": host, "handle": session_id}
    return row


def _isolate_unmanaged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_AGENT_SESSION_ID", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_OWNER_REF", raising=False)
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
    monkeypatch.setattr(cli, "_worktrees_get", lambda _key: None)


def test_bare_uuid_detection_and_workspace_exclusion() -> None:
    assert is_bare_uuid(UUID_A) is True
    assert is_bare_uuid(UUID_A.upper()) is True
    assert is_bare_uuid("wt-1234") is False
    assert is_bare_uuid(f"live:host-a:proj:{UUID_A}") is False
    assert is_bare_uuid(UUID_A.replace("-", "")) is False

    # A worktree whose handle/worktree_id happens to be a UUID must not match
    # bare-UUID session resolution.
    workspace_only = {
        "handle": UUID_A,
        "worktree_id": UUID_A,
        "session_id": UUID_B,
        "managed_session_id": None,
        "registered_session_id": UUID_B,
        "retained_managed_session_id": None,
        "observed_session_ids": [UUID_B],
        "identity_aliases": [],
    }
    assert row_matches_uuid(workspace_only, UUID_A) is False
    assert row_matches_uuid(workspace_only, UUID_B) is True
    assert row_matches_uuid(workspace_only, UUID_B.upper()) is True


def test_pre_merge_uuid_observations_distinguish_match_ambiguity_and_incomplete() -> None:
    local_report = {"bridges": [_row(UUID_A, machine="host-a", worktree_id="wt-a")]}
    remote_report = {"bridges": [_row(UUID_A, host="host-b", machine="host-b", worktree_id="wt-b")]}
    empty_report: dict[str, Any] = {"bridges": []}

    # Unique local match with complete inventory.
    resolved = resolve_uuid_observations(
        UUID_A,
        [("host-a", True, local_report), ("host-b", False, empty_report)],
        complete_strict=True,
    )
    assert resolved["local"] is True
    assert resolved["resolved_host"] is None
    assert resolved["bridge"]["session_id"] == UUID_A

    # Unique remote match with complete inventory.
    resolved_remote = resolve_uuid_observations(
        UUID_A,
        [("host-a", True, empty_report), ("host-b", False, remote_report)],
        complete_strict=True,
    )
    assert resolved_remote["local"] is False
    assert resolved_remote["resolved_host"] == "host-b"
    assert resolved_remote["bridge"]["route"]["host"] == "host-b"

    # Distinct local + remote owners -> 409 ambiguity, even when inventory is incomplete.
    with pytest.raises(BridgeSelectionError) as ambig:
        resolve_uuid_observations(
            UUID_A,
            [("host-a", True, local_report), ("host-b", False, remote_report)],
            complete_strict=False,
        )
    assert (ambig.value.status, ambig.value.reason) == (409, "ambiguous_bridge_selector")

    # Pre-merge distinct admission owners for the same workspace -> 409 ambiguity.
    managed_obs = _row(
        UUID_A, host="host-a", machine="host-b", worktree_id="wt-b",
        directory="/work/wt-b", registered=False, managed_id="managed-owner",
    )
    live_obs = _row(
        UUID_A, host="host-b", machine="host-b", worktree_id="wt-b",
        directory="/work/wt-b", registered=True,
    )
    with pytest.raises(BridgeSelectionError) as dual_owner:
        resolve_uuid_observations(
            UUID_A,
            [("host-a", True, {"bridges": [managed_obs]}), ("host-b", False, {"bridges": [live_obs]})],
            complete_strict=True,
        )
    assert (dual_owner.value.status, dual_owner.value.reason) == (409, "ambiguous_bridge_selector")

    # Passive non-owner cache row + single authoritative owner resolves cleanly.
    passive_obs = _row(
        UUID_A, host="host-a", machine="host-b", worktree_id="wt-b",
        directory="/work/wt-b", registered=False, managed_id=None,
    )
    collapsed = resolve_uuid_observations(
        UUID_A,
        [("host-a", True, {"bridges": [passive_obs]}), ("host-b", False, {"bridges": [live_obs]})],
        complete_strict=True,
    )
    assert collapsed["local"] is False
    assert collapsed["resolved_host"] == "host-b"

    # Option B fail-closed: 1 reachable match + incomplete inventory -> 503 incomplete.
    with pytest.raises(BridgeSelectionError) as partial_hit:
        resolve_uuid_observations(
            UUID_A,
            [("host-a", True, local_report)],
            complete_strict=False,
        )
    assert (partial_hit.value.status, partial_hit.value.reason) == (503, "bridge_inventory_incomplete")

    # 0 matches + incomplete inventory -> 503 incomplete.
    with pytest.raises(BridgeSelectionError) as partial_miss:
        resolve_uuid_observations(
            UUID_A,
            [("host-a", True, empty_report)],
            complete_strict=False,
        )
    assert (partial_miss.value.status, partial_miss.value.reason) == (503, "bridge_inventory_incomplete")

    # 0 matches + complete inventory -> 404 not found.
    with pytest.raises(BridgeSelectionError) as absent:
        resolve_uuid_observations(
            UUID_A,
            [("host-a", True, empty_report)],
            complete_strict=True,
        )
    assert (absent.value.status, absent.value.reason) == (404, "bridge_not_found")


@pytest.mark.asyncio
async def test_resolve_uuid_inventory_standalone_local_and_federated_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_declared_fleet, bridge_fleet_inventory, bridge_inventory

    async def fake_local(_request: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "version": 1,
            "host": "local-box",
            "complete": True,
            "complete_strict": True,
            "sources": {"live": {"availability": "available"}},
            "bridges": [_row(UUID_A, machine="local-box")],
        }

    monkeypatch.setattr(bridge_inventory, "inventory", fake_local)

    # Topology-free standalone daemon resolves local UUID with complete_strict=True.
    standalone_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(resolver=None)))
    result = await resolve_uuid_inventory(standalone_req, UUID_A)
    assert result["local"] is True
    assert result["resolved_host"] is None
    assert result["bridge"]["session_id"] == UUID_A

    # Standalone daemon returns 404 for absent UUID.
    with pytest.raises(BridgeSelectionError) as not_found:
        await resolve_uuid_inventory(standalone_req, UUID_B)
    assert (not_found.value.status, not_found.value.reason) == (404, "bridge_not_found")

    # Federated topology: remote host unreachable causes 503 even when local matched.
    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="local-box", ssh_environments=()),
        _local_platform="linux",
        machines={"local-box": SimpleNamespace(), "host-b": SimpleNamespace()},
        topology_errors=(),
        namespace_resolvers={},
    )
    monkeypatch.setattr(
        bridge_declared_fleet,
        "declared_sources",
        lambda _state, _excluded: (["local-box", "host-b"], {}, {"complete": True}),
    )

    async def fake_observe(_req: Any, hosts: list[str], **_kw: Any) -> dict[str, dict[str, Any]]:
        assert hosts == ["host-b"]
        return {
            "host-b": {
                "availability": "unavailable",
                "reason": "carrier_unavailable",
                "complete": False,
            }
        }

    monkeypatch.setattr(bridge_fleet_inventory, "_observe_hosts", fake_observe)
    fed_req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(resolver=resolver)))
    with pytest.raises(BridgeSelectionError) as incomplete:
        await resolve_uuid_inventory(fed_req, UUID_A)
    assert (incomplete.value.status, incomplete.value.reason) == (503, "bridge_inventory_incomplete")

    # Explicit --host local-box succeeds even while host-b is unreachable.
    pinned_local = await resolve_uuid_inventory(fed_req, UUID_A, host="local-box")
    assert pinned_local["local"] is True
    assert pinned_local["bridge"]["session_id"] == UUID_A


def test_send_bare_uuid_local_and_federated_and_typed_refusals(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Any,
    tmp_db: Any,
) -> None:
    _isolate_unmanaged(monkeypatch)
    # Register a live session with UUID_A in the real test API DB.
    tmp_db.execute_write("DELETE FROM live_sessions")
    api.post(
        "/api/v1/live-sessions",
        json={"session_id": UUID_A, "machine": "local-box", "worktree_id": "wt-a", "repo": "other-proj"},
    )

    client = BridgeClient("http://fixture", token="fixture")
    remote_submissions: list[tuple[str, dict[str, Any]]] = []

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {
                    "bridge_uuid_resolution": 1,
                    "live_exact_send": 1,
                    "remote_exact_live_prompt": 1,
                },
            }
        response = api.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        return response.json()

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)
    monkeypatch.setattr(
        cli,
        "_resolve_target",
        lambda *_a, **_kw: pytest.fail("bare UUID send must never launch or resume"),
    )

    # 1. Local bare UUID delivery (uppercase input matches lowercase UUID cleanly).
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda sid, **_kw: {
            "version": 1,
            "bridge": _row(UUID_A, machine="local-box", project="other-proj"),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    cli.main(["--json", "send", UUID_A.upper(), "hello local", "--idempotency-key", "k-local"])
    local_out = json.loads(capsys.readouterr().out)
    assert local_out["accepted"] is True
    assert local_out["session_id"] == UUID_A
    rows = tmp_db.execute_read("SELECT * FROM live_messages WHERE session_id=?", (UUID_A,))
    assert len(rows) == 1 and rows[0]["body"] == "hello local"

    # 2. Federated bare UUID delivery routes to remote host without --host flag.
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda sid, **_kw: {
            "version": 1,
            "bridge": _row(UUID_B, host="host-b", machine="host-b", project="remote-proj"),
            "resolved_host": "host-b",
            "local": False,
            "complete": True,
            "complete_strict": True,
        },
    )

    def submit_remote_live(host: str, **kwargs: Any) -> dict[str, Any]:
        remote_submissions.append((host, kwargs))
        return {
            "version": 1,
            "host": host,
            "session_id": kwargs["session_id"],
            "invocation_key": kwargs["invocation_key"],
            "sender": kwargs["sender"],
            "admission": "accepted",
            "message_id": 77,
        }

    monkeypatch.setattr(client, "submit_remote_exact_live_prompt", submit_remote_live)
    cli.main(["--json", "send", UUID_B, "hello remote", "--idempotency-key", "k-remote"])
    remote_out = json.loads(capsys.readouterr().out)
    assert remote_out["accepted"] is True
    assert remote_out["bridge"]["host"] == "host-b"
    assert remote_out["bridge"]["registered_session_id"] == UUID_B
    assert len(remote_submissions) == 1 and remote_submissions[0][0] == "host-b"

    # 3. Distinct typed refusals for no match (404/69), ambiguity (409/65), incomplete (503/69).
    for status, reason, expected_exit, expected_outcome, expected_retryable in [
        (404, "bridge_not_found", 69, "refused_unavailable", False),
        (409, "ambiguous_bridge_selector", 65, "refused_conflict", False),
        (503, "bridge_inventory_incomplete", 69, "refused_unavailable", True),
    ]:
        monkeypatch.setattr(
            client,
            "resolve_uuid_bridge",
            lambda _sid, s=status, r=reason, **_kw: (_ for _ in ()).throw(
                BridgeClientError(s, {"reason": r, "selector": UUID_B})
            ),
        )
        with pytest.raises(SystemExit) as exc:
            cli.main(["--json", "send", UUID_B, "hello"])
        assert exc.value.code == expected_exit
        err = json.loads(capsys.readouterr().out)
        assert err["outcome"] == expected_outcome
        assert err["reason"] == reason
        assert err["retryable"] is expected_retryable

    # 4. Dormant bare UUID match refuses without launching or resuming.
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(
                UUID_B, host="host-b", machine="host-b", status="dormant", registered=False,
            ),
            "resolved_host": "host-b",
            "local": False,
            "complete": True,
            "complete_strict": True,
        },
    )
    with pytest.raises(SystemExit) as dormant_exc:
        cli.main(["--json", "send", UUID_B, "wake?"])
    assert dormant_exc.value.code == 69
    assert json.loads(capsys.readouterr().out)["reason"] == "bridge_send_unavailable"

    # 5. Bare UUID with --force refuses early without entering replacement logic.
    with pytest.raises(SystemExit) as force_exc:
        cli.main(["--json", "send", UUID_B, "replace?", "--force"])
    assert force_exc.value.code == 2
    assert json.loads(capsys.readouterr().out)["reason"] == "bridge_send_options"


def test_sender_label_timeout_and_sanitization_and_real_inbox_send(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Any,
    tmp_db: Any,
) -> None:
    _isolate_unmanaged(monkeypatch)

    # 1. Timeout on worktree lookup + unsupported hostname chars -> deterministic valid ASCII.
    def timeout_worktree(_key: str) -> str | None:
        raise subprocess.TimeoutExpired(cmd=["agent-worktrees", "get", "worktree-dir"], timeout=8)

    monkeypatch.setattr(cli, "_worktrees_get", timeout_worktree)
    monkeypatch.delenv("USER", raising=False)
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: "Jane's Laptop™ (1)")
    label = session_targeting_cli._live_sender_label(argparse.Namespace())
    assert label == "Jane-s-Laptop-1"
    assert validate_caller_id(label, field="sender") == label
    ExactLivePromptBody(invocation_key="k1", sender=label, prompt="hi")

    # 2. All sources fail or contain only unsupported characters -> deterministic fallback.
    monkeypatch.setenv("USER", "日本語 🚀")
    monkeypatch.setattr(socket, "gethostname", lambda: (_ for _ in ()).throw(OSError("no host")))
    fallback = session_targeting_cli._live_sender_label(argparse.Namespace())
    assert fallback == "unknown-sender"
    assert validate_caller_id(fallback, field="sender") == fallback
    ExactLivePromptBody(invocation_key="k2", sender=fallback, prompt="hi")

    # 3. Windows trailing backslash and drive root handling.
    monkeypatch.setattr(cli, "_worktrees_get", lambda _k: r"C:\work\proj.worktrees\wt-win-1\\")
    assert session_targeting_cli._caller_worktree_handle() == "wt-win-1"
    monkeypatch.setattr(cli, "_worktrees_get", lambda _k: "C:\\")
    assert session_targeting_cli._caller_worktree_handle() is None

    # 4. Explicit --sender is preserved unchanged (not silently mutated).
    assert session_targeting_cli._live_sender_label(argparse.Namespace(sender="bad sender!")) == "bad sender!"

    # 5. Actual local inbox send succeeds after worktree lookup timeout at the real
    #    subprocess boundary, calling _caller_worktree_handle only once during delivery
    #    and omitting reply_to rather than using the fallback display label as a route.
    from agent_bridge import provider_process

    tmp_db.execute_write("DELETE FROM live_sessions")
    tmp_db.execute_write("DELETE FROM live_messages")
    monkeypatch.setattr(socket, "gethostname", lambda: "local-box")
    _isolate_unmanaged(monkeypatch)
    api.post(
        "/api/v1/live-sessions",
        json={"session_id": UUID_A, "machine": "local-box", "worktree_id": "wt-a", "repo": "demo"},
    )
    monkeypatch.delenv("USER", raising=False)
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: (_ for _ in ()).throw(OSError("no host")))
    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(shutil, "which", lambda _name: "agent-worktrees")
    monkeypatch.setattr(
        provider_process,
        "run_captured",
        lambda argv, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=argv, timeout=8)),
    )
    handle_calls = 0
    orig_handle = session_targeting_cli._caller_worktree_handle

    def counting_handle() -> str | None:
        nonlocal handle_calls
        handle_calls += 1
        return orig_handle()

    monkeypatch.setattr(session_targeting_cli, "_caller_worktree_handle", counting_handle)
    client = BridgeClient("http://fixture", token="fixture")

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_uuid_resolution": 1, "live_exact_send": 1},
            }
        response = api.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        return response.json()

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(UUID_A, machine="local-box", project="demo"),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)
    cli.main(["--json", "send", UUID_A, "after timeout", "--idempotency-key", "k-timeout"])
    out = json.loads(capsys.readouterr().out)
    assert out["accepted"] is True
    assert handle_calls == 1
    (msg,) = tmp_db.execute_read("SELECT * FROM live_messages WHERE session_id=?", (UUID_A,))
    assert msg["sender"] == "unknown-sender"
    assert msg["reply_to"] is None


@pytest.mark.parametrize("pre_args,post_args", [
    ([], []),
    (["--project", "demo"], []),
    ([], ["--all-projects"]),
    ([], ["--key", "custody-k1"]),
    (["--project", "demo"], ["--key", "custody-k2"]),
    ([], ["--all-projects", "--key", "custody-k3"]),
])
def test_custody_refusal_preserved_across_all_scopes_and_fallback_sender(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    pre_args: list[str],
    post_args: list[str],
) -> None:
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "stale-child")
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
    monkeypatch.setattr(cli, "_worktrees_get", lambda key: "host/harness/wt-1#stale-child" if key == "owner-ref" else None)
    monkeypatch.setattr(
        caller_context,
        "_caller_head",
        lambda _wid, **_kw: HeadInfo(tracked=True, active=True, head_session="current-head"),
    )
    monkeypatch.setattr(
        cli,
        "_get_client",
        lambda **_kw: SimpleNamespace(
            resolve_uuid_bridge=lambda *_a, **_k: pytest.fail("custody refusal must block resolution"),
            send_live_message=lambda *_a, **_k: pytest.fail("custody refusal must block admission"),
            submit_remote_exact_live_prompt=lambda *_a, **_k: pytest.fail("custody refusal must block admission"),
        ),
    )

    with pytest.raises(SystemExit) as exc:
        cli.main(["--json", *pre_args, "send", UUID_A, "blocked", *post_args])
    assert exc.value.code == 2
    assert "rebind the worktree" in capsys.readouterr().err


def test_managed_caller_probe_timeout_refuses_custody_without_admission(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "active-child")
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(
        cli,
        "_worktrees_get_probe",
        lambda _key: ("error", "TimeoutExpired"),
    )
    monkeypatch.setattr(
        cli,
        "_get_client",
        lambda **_kw: SimpleNamespace(
            resolve_uuid_bridge=lambda *_a, **_k: pytest.fail("probe timeout must block managed caller"),
        ),
    )

    with pytest.raises(SystemExit) as exc:
        cli.main(["--json", "send", UUID_A, "blocked on probe timeout", "--all-projects"])
    assert exc.value.code == 69
    captured = capsys.readouterr()
    err = captured.err.lower()
    assert "timed out" in err
    assert "not a binding mismatch" in err
    assert "not admitted" in err
    assert "rebind" not in err
    payload = json.loads(captured.out)
    assert payload["outcome"] == "refused_unavailable"
    assert payload["reason"] == "custody_lookup_timeout"
    assert payload["retryable"] is True
    assert payload["target"] == UUID_A


def test_managed_caller_slow_valid_lookup_admits_and_record_timeout_or_keyed_live_refuses(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Any,
    tmp_db: Any,
) -> None:
    from agent_bridge import agent_registry, provider_process

    tmp_db.execute_write("DELETE FROM live_sessions")
    tmp_db.execute_write("DELETE FROM live_messages")
    api.post(
        "/api/v1/live-sessions",
        json={"session_id": UUID_A, "machine": "local-box", "worktree_id": "wt-a", "repo": "demo"},
    )
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "active-head")
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(cli, "_worktrees_get_probe", cli._ORIGINAL_WORKTREES_GET_PROBE)
    monkeypatch.setattr(shutil, "which", lambda _name: "selected-worktrees")
    monkeypatch.setattr(agent_registry, "_agent_worktrees_bin", lambda: "selected-worktrees")

    # 1. Valid slow owner-ref (11.9s) and record (19.2s) succeed under bounded 30s custody budget.
    def slow_healthy(argv: list[str], *, timeout: float, **_kw: Any) -> SimpleNamespace:
        if argv[1:] == ["get", "owner-ref"]:
            if timeout < 12.0:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)
            return SimpleNamespace(returncode=0, stdout="host/demo/wt-head#active-head\n", stderr="")
        if argv[1:] == ["get", "worktree-dir"]:
            return SimpleNamespace(returncode=0, stdout="/work/wt-head\n", stderr="")
        if "record" in argv:
            if timeout < 20.0:
                raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "ok": True,
                    "worktree": {"id": "wt-head", "repo": "demo", "last_session_id": "active-head"},
                }),
                stderr="",
            )
        raise AssertionError(f"unexpected argv {argv}")

    monkeypatch.setattr(provider_process, "run_captured", slow_healthy)
    client = BridgeClient("http://fixture", token="fixture")

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_uuid_resolution": 1, "live_exact_send": 1},
            }
        response = api.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        return response.json()

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(UUID_A, machine="local-box", project="demo"),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)
    cli.main(["--json", "send", UUID_A, "slow healthy custody", "--notify", "--idempotency-key", "k-slow-ok"])
    ok_out = json.loads(capsys.readouterr().out)
    assert ok_out["accepted"] is True
    assert len(tmp_db.execute_read("SELECT * FROM live_messages WHERE session_id=?", (UUID_A,))) == 1

    # 2. Record timeout on keyed qualified live notification refuses before admission with retryable 69.
    def record_timeout(argv: list[str], *, timeout: float, **_kw: Any) -> SimpleNamespace:
        if argv[1:] == ["get", "owner-ref"]:
            return SimpleNamespace(returncode=0, stdout="host/demo/wt-head#active-head\n", stderr="")
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

    monkeypatch.setattr(provider_process, "run_captured", record_timeout)
    monkeypatch.setattr(
        cli,
        "_get_client",
        lambda **_kw: SimpleNamespace(
            send_remote_live_message=lambda *_a, **_k: pytest.fail("record timeout must block admission"),
            send_live_message=lambda *_a, **_k: pytest.fail("record timeout must block admission"),
        ),
    )
    qualified = "live:remote-box:demo:peer-wt"
    with pytest.raises(SystemExit) as live_exc:
        cli.main(["--json", "send", qualified, "blocked notify", "--notify", "--key", "k-live-timeout"])
    assert live_exc.value.code == 69
    live_cap = capsys.readouterr()
    assert "not a binding mismatch" in live_cap.err.lower()
    assert "not admitted" in live_cap.err.lower()
    assert "rebind" not in live_cap.err.lower()
    live_payload = json.loads(live_cap.out)
    assert live_payload["outcome"] == "refused_unavailable"
    assert live_payload["reason"] == "custody_lookup_timeout"
    assert live_payload["retryable"] is True
    assert live_payload["target"] == qualified


def test_fallback_sender_never_bypasses_server_auth_or_inbox_custody_refusal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _isolate_unmanaged(monkeypatch)
    monkeypatch.delenv("USER", raising=False)
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: (_ for _ in ()).throw(OSError("no host")))

    client = BridgeClient("http://fixture", token="fixture")
    seen_senders: list[str] = []

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_uuid_resolution": 1, "live_exact_send": 1},
            }
        if method == "POST" and path.endswith("/messages"):
            seen_senders.append(body["sender"])
            raise BridgeClientError(
                409,
                {"code": "retained_inbox_refused", "message": "custody refused"},
            )
        raise AssertionError(f"unexpected request {method} {path}")

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(UUID_A, machine="local-box", project="demo"),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--json", "send", UUID_A, "attempt"])
    assert exc.value.code == 69
    payload = json.loads(capsys.readouterr().out)
    assert payload["outcome"] == "refused_unavailable"
    assert payload["reason"] == "retained_inbox_refused"
    assert seen_senders == ["unknown-sender"]


def test_keyed_retry_pins_sender_and_host_and_surfaces_typed_uuid_refusal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Any,
    tmp_db: Any,
) -> None:
    _isolate_unmanaged(monkeypatch)
    tmp_db.execute_write("DELETE FROM live_sessions")
    tmp_db.execute_write("DELETE FROM live_messages")
    api.post(
        "/api/v1/live-sessions",
        json={"session_id": UUID_A, "machine": "local-box", "worktree_id": "wt-a", "repo": "demo"},
    )
    monkeypatch.delenv("USER", raising=False)
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: (_ for _ in ()).throw(OSError("no host")))

    client = BridgeClient("http://fixture", token="fixture")
    attempt = 0

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        nonlocal attempt
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_uuid_resolution": 1, "live_exact_send": 1},
            }
        response = api.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        result = response.json()
        if method == "POST":
            attempt += 1
            if attempt == 1:
                raise BridgeClientError(500, "lost response after commit")
        return result

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(UUID_A, machine="local-box", project="demo"),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    # Attempt 1: worktree lookup times out at subprocess boundary -> pins fallback
    # sender "unknown-sender", commits to inbox, loses response (exit 70 unknown).
    from agent_bridge import provider_process

    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(shutil, "which", lambda _name: "agent-worktrees")
    monkeypatch.setattr(
        provider_process,
        "run_captured",
        lambda argv, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=argv, timeout=8)),
    )
    with pytest.raises(SystemExit) as first_exc:
        cli.main(["--json", "send", UUID_A, "idempotent", "--key", "uuid-retry-1"])
    assert first_exc.value.code == 70
    capsys.readouterr()

    # Attempt 2: worktree lookup now recovers ("wt-recovered"), yet the pinned
    # sender ("unknown-sender") is reused so duplicate detection succeeds cleanly!
    monkeypatch.setattr(
        cli,
        "_worktrees_get",
        lambda k: "/work/wt-recovered" if k == "worktree-dir" else (
            "host/demo/wt-recovered" if k == "owner-ref" else None
        ),
    )
    cli.main(["--json", "send", UUID_A, "idempotent", "--key", "uuid-retry-1"])
    second_out = json.loads(capsys.readouterr().out)
    assert second_out["outcome"] == "duplicate"
    assert len(tmp_db.execute_read("SELECT * FROM live_messages WHERE session_id=?", (UUID_A,))) == 1

    # Keyed send with incomplete inventory surfaces typed 503 refusal (not generic).
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: (_ for _ in ()).throw(
            BridgeClientError(503, {"reason": "bridge_inventory_incomplete", "selector": UUID_B})
        ),
    )
    with pytest.raises(SystemExit) as inc_exc:
        cli.main(["--json", "send", UUID_B, "hi", "--key", "uuid-inc-1"])
    assert inc_exc.value.code == 69
    inc_out = json.loads(capsys.readouterr().out)
    assert inc_out["reason"] == "bridge_inventory_incomplete"
    assert inc_out["retryable"] is True


def test_http_route_resolve_uuid_returns_typed_statuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge import bridge_uuid_resolution

    app = FastAPI()
    app.include_router(resume_router)
    http = TestClient(app)

    async def fake_resolve(_req: Any, sid: str, **_kw: Any) -> dict[str, Any]:
        if sid == UUID_A:
            return {
                "version": 1,
                "bridge": _row(UUID_A, host="host-b", machine="host-b"),
                "resolved_host": "host-b",
                "local": False,
                "complete": True,
                "complete_strict": True,
                "sources": {},
            }
        raise BridgeSelectionError(409, "ambiguous_bridge_selector")

    monkeypatch.setattr(bridge_uuid_resolution, "resolve_uuid_inventory", fake_resolve)
    ok = http.get(f"/api/v1/bridges/resolve-uuid/{UUID_A}")
    assert ok.status_code == 200
    assert ok.json()["resolved_host"] == "host-b"

    conflict = http.get(f"/api/v1/bridges/resolve-uuid/{UUID_B}")
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["reason"] == "ambiguous_bridge_selector"


def test_managed_caller_nonzero_probe_exit_refuses_custody(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_bridge import provider_process

    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "active-child")
    monkeypatch.setattr(cli, "_PROJECT_OVERRIDE", None)
    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(shutil, "which", lambda _name: "agent-worktrees")
    monkeypatch.setattr(
        provider_process,
        "run_captured",
        lambda _argv, **_kw: SimpleNamespace(returncode=1, stdout="", stderr="config error"),
    )
    monkeypatch.setattr(
        cli,
        "_get_client",
        lambda **_kw: SimpleNamespace(
            resolve_uuid_bridge=lambda *_a, **_k: pytest.fail("nonzero custody exit must block resolution"),
        ),
    )

    with pytest.raises(SystemExit) as exc:
        cli.main(["--json", "send", UUID_A, "blocked on nonzero exit", "--all-projects"])
    assert exc.value.code == 2
    assert "custody lookup failed" in capsys.readouterr().err


def test_legacy_fallback_reads_per_host_and_refuses_dual_remote_owners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = BridgeClient("http://fixture", token="fixture")

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        params = kwargs.get("params") or {}
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_inventory": 2, "bridge_fleet": 1},
            }
        if path == "/api/v1/bridges":
            if params.get("local_only") == "true":
                return {
                    "version": 1,
                    "identity_version": 2,
                    "host": "host-a",
                    "complete": True,
                    "complete_strict": True,
                    "sources": {"live": {"availability": "available"}},
                    "bridges": [],
                }
            if params.get("fleet") == "true":
                # Simulate a merged fleet response collapsing two remote owners
                # for the same workspace/UUID into a single apparently-complete row.
                return {
                    "version": 1,
                    "identity_version": 2,
                    "complete": True,
                    "complete_strict": True,
                    "sources": {
                        "hosts": {
                            "host-a": {"availability": "available", "local": True, "complete": True},
                            "host-b": {"availability": "available", "complete": True},
                            "host-c": {"availability": "available", "complete": True},
                        }
                    },
                    "bridges": [
                        _row(UUID_A, host="host-b", machine="host-b", worktree_id="wt-shared"),
                    ],
                }
            if params.get("hosts") == "host-b":
                return {
                    "version": 1,
                    "identity_version": 2,
                    "complete": True,
                    "complete_strict": True,
                    "sources": {"hosts": {"host-b": {"availability": "available", "complete": True}}},
                    "bridges": [
                        _row(
                            UUID_A, host="host-b", machine="host-b", worktree_id="wt-shared",
                            directory="/work/wt-shared", registered=True,
                        ),
                    ],
                }
            if params.get("hosts") == "host-c":
                return {
                    "version": 1,
                    "identity_version": 2,
                    "complete": True,
                    "complete_strict": True,
                    "sources": {"hosts": {"host-c": {"availability": "available", "complete": True}}},
                    "bridges": [
                        _row(
                            UUID_A, host="host-c", machine="host-b", worktree_id="wt-shared",
                            directory="/work/wt-shared", registered=False, managed_id="managed-c",
                        ),
                    ],
                }
        raise AssertionError(f"unexpected request {method} {path} {params}")

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(BridgeClientError) as exc:
        client.resolve_uuid_bridge(UUID_A)
    assert exc.value.status == 409
    assert isinstance(exc.value.detail, dict)
    assert exc.value.detail["reason"] == "ambiguous_bridge_selector"


@pytest.mark.parametrize("flags", [
    ["--notify"],
    ["--wait-reply"],
    ["--legacy-selector"],
    ["--notify", "--key", "spec-k1"],
    ["--legacy-selector", "--key", "spec-k2"],
])
@pytest.mark.parametrize("status,reason,expected_exit", [
    (409, "ambiguous_bridge_selector", 65),
    (503, "bridge_inventory_incomplete", 69),
])
def test_specialized_and_keyed_uuid_sends_resolve_before_local_live_fast_path(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    status: int,
    reason: str,
    expected_exit: int,
) -> None:
    _isolate_unmanaged(monkeypatch)
    client = SimpleNamespace(
        resolve_live_session=lambda _target: {"session_id": UUID_A},
        resolve_uuid_bridge=lambda _sid, **_kw: (_ for _ in ()).throw(
            BridgeClientError(status, {"reason": reason, "selector": UUID_A})
        ),
        send_live_message=lambda *_a, **_k: pytest.fail("must not admit before scoped UUID resolution"),
        submit_remote_exact_live_prompt=lambda *_a, **_k: pytest.fail("must not admit remotely"),
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--json", "send", UUID_A, "ping", *flags])
    assert exc.value.code == expected_exit
    payload = json.loads(capsys.readouterr().out)
    assert payload["reason"] == reason


@pytest.mark.parametrize("key_flags", [[], ["--key", "local-alias-k1"]])
def test_local_host_alias_stays_on_local_admission_for_initial_and_keyed_sends(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Any,
    tmp_db: Any,
    key_flags: list[str],
) -> None:
    _isolate_unmanaged(monkeypatch)
    tmp_db.execute_write("DELETE FROM live_sessions")
    tmp_db.execute_write("DELETE FROM live_messages")
    api.post(
        "/api/v1/live-sessions",
        json={"session_id": UUID_A, "machine": "local-box", "worktree_id": "wt-a", "repo": "demo"},
    )
    client = BridgeClient("http://fixture", token="fixture")

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_uuid_resolution": 1, "live_exact_send": 1},
            }
        response = api.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        return response.json()

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **kw: {
            "version": 1,
            "bridge": _row(UUID_A, host="local-box", machine="local-box", project="demo"),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    monkeypatch.setattr(
        client,
        "submit_remote_exact_live_prompt",
        lambda *_a, **_k: pytest.fail("local --host alias must not use remote admission"),
    )
    monkeypatch.setattr(
        client,
        "submit_remote_native_prompt",
        lambda *_a, **_k: pytest.fail("local --host alias must not use remote admission"),
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    cli.main(["--json", "send", UUID_A, "via local alias", "--host", "local-alias", *key_flags])
    out = json.loads(capsys.readouterr().out)
    assert out["accepted"] is True
    assert out["session_id"] == UUID_A
    rows = tmp_db.execute_read("SELECT * FROM live_messages WHERE session_id=?", (UUID_A,))
    assert len(rows) == 1 and rows[0]["body"] == "via local alias"


def test_all_projects_overrides_explicit_project_for_bare_uuid_send(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Any,
    tmp_db: Any,
) -> None:
    _isolate_unmanaged(monkeypatch)
    tmp_db.execute_write("DELETE FROM live_sessions")
    tmp_db.execute_write("DELETE FROM live_messages")
    api.post(
        "/api/v1/live-sessions",
        json={"session_id": UUID_A, "machine": "local-box", "worktree_id": "wt-a", "repo": "proj-b"},
    )
    client = BridgeClient("http://fixture", token="fixture")
    seen_projects: list[str | None] = []

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_uuid_resolution": 1, "live_exact_send": 1},
            }
        response = api.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        return response.json()

    def resolve_uuid(_sid: str, **kw: Any) -> dict[str, Any]:
        seen_projects.append(kw.get("project"))
        return {
            "version": 1,
            "bridge": _row(UUID_A, machine="local-box", project="proj-b"),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        }

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(client, "resolve_uuid_bridge", resolve_uuid)
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    cli.main(["--json", "--project", "proj-a", "send", UUID_A, "cross project", "--all-projects"])
    out = json.loads(capsys.readouterr().out)
    assert out["accepted"] is True
    assert seen_projects == [None]


@pytest.mark.asyncio
async def test_local_evidence_expiring_during_remote_collection_returns_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import (
        bridge_declared_fleet,
        bridge_fleet_inventory,
        bridge_inventory,
    )

    clock = [100.0]

    def fake_monotonic() -> float:
        return clock[0]

    def fresh_snapshot(age: float = 1.0, budget: float = 10.0) -> dict[str, Any]:
        return {
            "availability": "available",
            "state": "within_budget",
            "health": "healthy",
            "age_seconds": age,
            "budget_s": budget,
        }

    async def fake_local(_request: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "version": 1,
            "host": "local-box",
            "complete": True,
            "complete_strict": True,
            "source_freshness_version": 1,
            "freshness_sample_offset_s": 0.0,
            "sources": {
                "managed": fresh_snapshot(),
                "session_host": fresh_snapshot(),
                "standalone_session_host": fresh_snapshot(),
                "extension": fresh_snapshot(),
                "worktrees": {
                    "completeness": "complete",
                    "freshness": "fresh",
                    "sources": {"demo": fresh_snapshot()},
                },
            },
            "bridges": [],
        }

    async def fake_observe(_req: Any, hosts: list[str], **_kw: Any) -> dict[str, dict[str, Any]]:
        assert hosts == ["host-b"]
        # Advance clock past the local 10s freshness budget while remote collection runs.
        clock[0] = 125.0
        return {
            "host-b": {
                "version": 1,
                "availability": "available",
                "complete": True,
                "complete_strict": True,
                "identity_complete": True,
                "source_freshness_version": 1,
                "freshness_sample_offset_s": 0.0,
                "sources": {
                    "managed": fresh_snapshot(budget=60.0),
                    "session_host": fresh_snapshot(budget=60.0),
                    "standalone_session_host": fresh_snapshot(budget=60.0),
                    "extension": fresh_snapshot(budget=60.0),
                    "worktrees": {
                        "completeness": "complete",
                        "freshness": "fresh",
                        "sources": {"demo": fresh_snapshot(budget=60.0)},
                    },
                },
                "bridges": [_row(UUID_A, host="host-b", machine="host-b")],
            }
        }

    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="local-box", ssh_environments=()),
        _local_platform="linux",
        machines={"local-box": SimpleNamespace(), "host-b": SimpleNamespace()},
        topology_errors=(),
        namespace_resolvers={},
    )
    monkeypatch.setattr(time, "monotonic", fake_monotonic)
    monkeypatch.setattr(bridge_inventory, "inventory", fake_local)
    monkeypatch.setattr(
        bridge_declared_fleet,
        "declared_sources",
        lambda _state, _excluded: (["local-box", "host-b"], {}, {"complete": True}),
    )
    monkeypatch.setattr(bridge_fleet_inventory, "_observe_hosts", fake_observe)

    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(resolver=resolver)))
    with pytest.raises(BridgeSelectionError) as exc:
        await resolve_uuid_inventory(req, UUID_A)
    assert (exc.value.status, exc.value.reason) == (503, "bridge_inventory_incomplete")


def test_keyed_workspace_retry_pins_sender_and_reply_to_after_lookup_recovery(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Any,
    tmp_db: Any,
) -> None:
    from agent_bridge import provider_process

    _isolate_unmanaged(monkeypatch)
    tmp_db.execute_write("DELETE FROM live_sessions")
    tmp_db.execute_write("DELETE FROM live_messages")
    api.post(
        "/api/v1/live-sessions",
        json={"session_id": "live-ws-1", "machine": "local-box", "worktree_id": "workspace-a", "repo": "demo"},
    )
    monkeypatch.delenv("USER", raising=False)
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setattr(socket, "gethostname", lambda: (_ for _ in ()).throw(OSError("no host")))

    client = BridgeClient("http://fixture", token="fixture")
    attempt = 0

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        nonlocal attempt
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"live_exact_send": 1},
            }
        response = api.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        result = response.json()
        if method == "POST":
            attempt += 1
            if attempt == 1:
                raise BridgeClientError(500, "lost response after commit")
        return result

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "resolve_bridge",
        lambda *_a, **_kw: {
            "bridge": {
                "status": "running",
                "session_id": "live-ws-1",
                "registered_session_id": "live-ws-1",
                "managed_session_id": None,
            }
        },
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)
    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(shutil, "which", lambda _name: "agent-worktrees")
    monkeypatch.setattr(
        provider_process,
        "run_captured",
        lambda argv, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=argv, timeout=8)),
    )

    with pytest.raises(SystemExit) as first_exc:
        cli.main([
            "--json", "--project", "demo", "send", "workspace-a", "retry workspace",
            "--caller", "explicit-caller", "--key", "ws-retry-1",
        ])
    assert first_exc.value.code == 70
    capsys.readouterr()

    # Worktree lookup recovers on retry; pinned sender/reply-to keep duplicate match intact.
    monkeypatch.setattr(
        cli,
        "_worktrees_get",
        lambda k: "/work/wt-recovered" if k == "worktree-dir" else (
            "host/demo/wt-recovered" if k == "owner-ref" else None
        ),
    )
    cli.main([
        "--json", "--project", "demo", "send", "workspace-a", "retry workspace",
        "--caller", "explicit-caller", "--key", "ws-retry-1",
    ])
    second_out = json.loads(capsys.readouterr().out)
    assert second_out["outcome"] == "duplicate"
    assert len(tmp_db.execute_read("SELECT * FROM live_messages WHERE session_id='live-ws-1'")) == 1


def test_specialized_uuid_send_binds_exact_session_and_refuses_rollover(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api: Any,
    tmp_db: Any,
) -> None:
    _isolate_unmanaged(monkeypatch)
    tmp_db.execute_write("DELETE FROM live_sessions")
    tmp_db.execute_write("DELETE FROM live_messages")
    now = time.time()
    tmp_db.register_live_session(
        UUID_A, machine="local-box", cwd="/workspace", worktree_id="wt-a", repo="demo",
        branch="dev", pid=42, role=None, process_started_at=now - 60, now=now,
    )
    tmp_db.execute_write("UPDATE live_sessions SET cli_mode=1 WHERE session_id=?", (UUID_A,))
    client = BridgeClient("http://fixture", token="fixture")
    seen_posts: list[dict[str, Any]] = []

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_uuid_resolution": 1, "live_exact_send": 1},
            }
        if method == "POST":
            seen_posts.append(dict(body or {}))
            # Roll over UUID_A -> UUID_B right before enqueue.
            assert tmp_db.register_live_session(
                UUID_B, machine="local-box", cwd="/workspace", worktree_id="wt-a", repo="demo",
                branch="dev", pid=42, role=None, process_started_at=now - 60, now=now + 1,
            ) == "live"
            assert tmp_db.get_live_session(UUID_A)["session_id"] == UUID_B
        response = api.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        return response.json()

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(UUID_A, machine="local-box", project="demo"),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--json", "send", UUID_A, "heads up", "--notify"])
    assert exc.value.code == 69
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "refused_unavailable"
    assert len(seen_posts) == 1
    assert seen_posts[0]["exact_session"] is True
    assert seen_posts[0]["expected_session_id"] == UUID_A
    assert tmp_db.execute_read("SELECT * FROM live_messages") == []


def test_keyed_legacy_selector_managed_uuid_deduplicates_after_lost_response(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session_manager: Any,
    tmp_db: Any,
    mock_acp_client: Any,
) -> None:
    from agent_bridge.routes.sessions import router as sessions_router

    prepare = importlib.import_module("tests.test_native_bound_prompt").prepare
    _isolate_unmanaged(monkeypatch)
    prepare(session_manager, tmp_db, mock_acp_client)
    mock_acp_client.is_running = False
    tmp_db.execute_write("UPDATE sessions SET acp_session_id=? WHERE id='bridge-a'", (UUID_A,))
    app = FastAPI()
    app.state.session_manager = session_manager
    app.include_router(sessions_router)
    http = TestClient(app)

    client = BridgeClient("http://fixture", token="fixture")
    attempt = 0

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        nonlocal attempt
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {
                    "bridge_uuid_resolution": 1,
                    "durable_managed_messages": 1,
                },
            }
        response = http.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        result = response.json()
        if method == "POST":
            attempt += 1
            if attempt == 1:
                raise BridgeClientError(500, "lost response after commit")
        return result

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "submit_prompt",
        lambda *_a, **_k: pytest.fail("keyed managed UUID send must not call unkeyed submit_prompt"),
    )
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(
                UUID_A, machine="local-box", project="demo", registered=False, managed_id="bridge-a",
            ),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    with pytest.raises(SystemExit) as first_exc:
        cli.main([
            "--json", "send", UUID_A, "managed retry", "--legacy-selector", "--key", "mgd-uuid-k1",
        ])
    assert first_exc.value.code == 70
    capsys.readouterr()

    cli.main([
        "--json", "send", UUID_A, "managed retry", "--legacy-selector", "--key", "mgd-uuid-k1",
    ])
    second_out = json.loads(capsys.readouterr().out)
    assert second_out["outcome"] == "duplicate"
    assert len(tmp_db.execute_read("SELECT * FROM pending_prompts")) == 1


@pytest.mark.asyncio
async def test_federated_retained_anchor_collision_and_missing_retained_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import (
        bridge_declared_fleet,
        bridge_fleet_inventory,
        bridge_inventory,
    )

    def fresh_snap(budget: float = 60.0) -> dict[str, Any]:
        return {
            "availability": "available",
            "state": "within_budget",
            "health": "healthy",
            "age_seconds": 1.0,
            "budget_s": budget,
        }

    def fresh_sources() -> dict[str, Any]:
        return {
            "managed": fresh_snap(),
            "session_host": fresh_snap(),
            "standalone_session_host": fresh_snap(),
            "extension": fresh_snap(),
            "worktrees": {
                "completeness": "complete",
                "freshness": "fresh",
                "sources": {"demo": fresh_snap()},
            },
        }

    async def fake_local(_req: Any, **_kw: Any) -> dict[str, Any]:
        return {
            "version": 1,
            "identity_version": 3,
            "host": "local-box",
            "complete": True,
            "complete_strict": True,
            "source_freshness_version": 1,
            "freshness_sample_offset_s": 0.0,
            "sources": fresh_sources(),
            "bridges": [_row(UUID_A, machine="local-box")],
        }

    resolver = SimpleNamespace(
        _local_machine=SimpleNamespace(key="local-box", ssh_environments=()),
        _local_platform="linux",
        machines={"local-box": SimpleNamespace(), "host-b": SimpleNamespace()},
        topology_errors=(),
        namespace_resolvers={},
    )
    monkeypatch.setattr(bridge_inventory, "inventory", fake_local)
    monkeypatch.setattr(
        bridge_declared_fleet,
        "declared_sources",
        lambda _state, _excluded: (["local-box", "host-b"], {}, {"complete": True}),
    )

    # 1. Remote host returns identity_version=2 (no retained expansion) -> 503 incomplete.
    async def remote_v2(_req: Any, hosts: list[str], **_kw: Any) -> dict[str, dict[str, Any]]:
        assert hosts == ["host-b"]
        return {
            "host-b": {
                "version": 1,
                "identity_version": 2,
                "availability": "available",
                "complete": True,
                "complete_strict": True,
                "identity_complete": True,
                "retained_complete": False,
                "source_freshness_version": 1,
                "freshness_sample_offset_s": 0.0,
                "sources": fresh_sources(),
                "bridges": [],
            }
        }

    monkeypatch.setattr(bridge_fleet_inventory, "_observe_hosts", remote_v2)
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(resolver=resolver)))
    with pytest.raises(BridgeSelectionError) as missing_retained:
        await resolve_uuid_inventory(req, UUID_A)
    assert (missing_retained.value.status, missing_retained.value.reason) == (
        503, "bridge_inventory_incomplete",
    )

    # 2. Remote host returns identity_version=3 with dormant retained managed anchor
    #    carrying the same UUID -> 409 ambiguity, never false unique local match.
    retained_remote = _row(
        UUID_A, host="host-b", machine="host-b", worktree_id="anchor-wt",
        status="dormant", registered=False, managed_id=None,
    )
    retained_remote["retained_managed_session_id"] = "retained-mgd-1"

    async def remote_v3_collision(_req: Any, hosts: list[str], **_kw: Any) -> dict[str, dict[str, Any]]:
        return {
            "host-b": {
                "version": 1,
                "identity_version": 3,
                "availability": "available",
                "complete": True,
                "complete_strict": True,
                "identity_complete": True,
                "retained_complete": True,
                "source_freshness_version": 1,
                "freshness_sample_offset_s": 0.0,
                "sources": fresh_sources(),
                "bridges": [retained_remote],
            }
        }

    monkeypatch.setattr(bridge_fleet_inventory, "_observe_hosts", remote_v3_collision)
    with pytest.raises(BridgeSelectionError) as collision:
        await resolve_uuid_inventory(req, UUID_A)
    assert (collision.value.status, collision.value.reason) == (
        409, "ambiguous_bridge_selector",
    )


def test_legacy_fallback_detects_local_host_without_local_field_and_revalidates_freshness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fresh_snap(age: float = 1.0, budget: float = 10.0) -> dict[str, Any]:
        return {
            "availability": "available",
            "state": "within_budget",
            "health": "healthy",
            "age_seconds": age,
            "budget_s": budget,
        }

    def fresh_sources(budget: float = 10.0) -> dict[str, Any]:
        return {
            "managed": fresh_snap(budget=budget),
            "session_host": fresh_snap(budget=budget),
            "standalone_session_host": fresh_snap(budget=budget),
            "extension": fresh_snap(budget=budget),
            "worktrees": {
                "completeness": "complete",
                "freshness": "fresh",
                "sources": {"demo": fresh_snap(budget=budget)},
            },
        }

    # 1. Older daemon omits sources.hosts[host].local; --host local-alias must still
    #    resolve as local=True, resolved_host=None.
    client = BridgeClient("http://fixture", token="fixture")

    def request_local_alias(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        params = kwargs.get("params") or {}
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_inventory": 3, "bridge_fleet": 1},
            }
        if path == "/api/v1/machines":
            return {
                "machines": [
                    {
                        "key": "local-box",
                        "is_local": True,
                        "local_platform": "linux",
                        "ssh_environments": [{"name": "linux", "alias": "local-alias"}],
                    }
                ],
                "topology_errors": [],
            }
        if path == "/api/v1/bridges":
            if params.get("hosts") == "local-alias":
                return {
                    "version": 1,
                    "identity_version": 2,
                    "complete": True,
                    "complete_strict": True,
                    "sources": {
                        "hosts": {
                            "local-alias": {
                                "availability": "available",
                                "complete": True,
                                "source_freshness_version": 1,
                                "freshness_sample_offset_s": 0.0,
                                "sources": fresh_sources(budget=60.0),
                            }
                        }
                    },
                    "bridges": [_row(UUID_A, host="local-alias", machine="local-box")],
                }
            if params.get("local_only") == "true":
                ver = 3 if params.get("include_retained_managed") == "true" else 2
                return {
                    "version": 1,
                    "identity_version": ver,
                    "host": "local-box",
                    "complete": True,
                    "complete_strict": True,
                    "source_freshness_version": 1,
                    "freshness_sample_offset_s": 0.0,
                    "sources": fresh_sources(budget=60.0),
                    "bridges": [_row(UUID_A, machine="local-box")],
                }
        raise AssertionError(f"unexpected request {method} {path} {params}")

    monkeypatch.setattr(client, "_request", request_local_alias)
    resolved = client.resolve_uuid_bridge(UUID_A, host="local-alias")
    assert resolved["local"] is True
    assert resolved["resolved_host"] is None

    # 2. Legacy fallback revalidates every snapshot's freshness at final selection:
    #    if local expires while reading a remote host, return 503 incomplete.
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def request_expiring(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        params = kwargs.get("params") or {}
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_inventory": 2, "bridge_fleet": 1},
            }
        if path == "/api/v1/machines":
            return {"machines": [], "topology_errors": []}
        if path == "/api/v1/bridges":
            if params.get("local_only") == "true":
                return {
                    "version": 1,
                    "identity_version": 2,
                    "host": "local-box",
                    "complete": True,
                    "complete_strict": True,
                    "source_freshness_version": 1,
                    "freshness_sample_offset_s": 0.0,
                    "sources": fresh_sources(budget=10.0),
                    "bridges": [],
                }
            if params.get("fleet") == "true":
                return {
                    "version": 1,
                    "identity_version": 2,
                    "complete": True,
                    "complete_strict": True,
                    "sources": {
                        "hosts": {
                            "local-box": {"availability": "available", "complete": True},
                            "host-b": {"availability": "available", "complete": True},
                        }
                    },
                    "bridges": [],
                }
            if params.get("hosts") == "host-b":
                # Local 10s budget expires while reading host-b.
                clock[0] = 125.0
                return {
                    "version": 1,
                    "identity_version": 2,
                    "complete": True,
                    "complete_strict": True,
                    "sources": {
                        "hosts": {
                            "host-b": {
                                "availability": "available",
                                "complete": True,
                                "source_freshness_version": 1,
                                "freshness_sample_offset_s": 0.0,
                                "sources": fresh_sources(budget=60.0),
                            }
                        }
                    },
                    "bridges": [_row(UUID_A, host="host-b", machine="host-b")],
                }
        raise AssertionError(f"unexpected request {method} {path} {params}")

    monkeypatch.setattr(client, "_request", request_expiring)
    with pytest.raises(BridgeClientError) as expired:
        client.resolve_uuid_bridge(UUID_A)
    assert expired.value.status == 503
    assert isinstance(expired.value.detail, dict)
    assert expired.value.detail["reason"] == "bridge_inventory_incomplete"


def test_unkeyed_legacy_selector_managed_uuid_refuses_rollover(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session_manager: Any,
    tmp_db: Any,
    mock_acp_client: Any,
) -> None:
    from agent_bridge.routes.sessions import router as sessions_router

    prepare = importlib.import_module("tests.test_native_bound_prompt").prepare
    _isolate_unmanaged(monkeypatch)
    session = prepare(session_manager, tmp_db, mock_acp_client)
    mock_acp_client.is_running = False
    tmp_db.execute_write("UPDATE sessions SET acp_session_id=? WHERE id='bridge-a'", (UUID_A,))
    session.acp_session_id = UUID_B  # Rolled over to UUID_B before admission.
    tmp_db.execute_write("UPDATE sessions SET acp_session_id=? WHERE id='bridge-a'", (UUID_B,))
    app = FastAPI()
    app.state.session_manager = session_manager
    app.include_router(sessions_router)
    http = TestClient(app)

    client = BridgeClient("http://fixture", token="fixture")

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {
                    "bridge_uuid_resolution": 1,
                    "native_send_no_resume": 1,
                },
            }
        response = http.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        return response.json()

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "submit_prompt",
        lambda *_a, **_k: pytest.fail("unkeyed managed UUID send must use native-bound no-resume admission"),
    )
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(
                UUID_A, machine="local-box", project="demo", registered=False, managed_id="bridge-a",
            ),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--json", "send", UUID_A, "no rollover", "--legacy-selector"])
    assert exc.value.code == 69
    out = json.loads(capsys.readouterr().out)
    assert out["reason"] == "expected_native_mismatch"
    assert session.turn_count == 0


def test_keyed_managed_uuid_pins_caller_id_and_checks_custody_once_per_attempt(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    session_manager: Any,
    tmp_db: Any,
    mock_acp_client: Any,
) -> None:
    from agent_bridge import provider_process
    from agent_bridge.routes.sessions import router as sessions_router

    prepare = importlib.import_module("tests.test_native_bound_prompt").prepare
    _isolate_unmanaged(monkeypatch)
    prepare(session_manager, tmp_db, mock_acp_client)
    mock_acp_client.is_running = False
    tmp_db.execute_write("UPDATE sessions SET acp_session_id=? WHERE id='bridge-a'", (UUID_A,))
    app = FastAPI()
    app.state.session_manager = session_manager
    app.include_router(sessions_router)
    http = TestClient(app)

    client = BridgeClient("http://fixture", token="fixture")
    attempt = 0

    def request(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        nonlocal attempt
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {
                    "bridge_uuid_resolution": 1,
                    "durable_managed_messages": 1,
                },
            }
        response = http.request(method, path, json=body)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        result = response.json()
        if method == "POST":
            attempt += 1
            if attempt == 1:
                raise BridgeClientError(500, "lost response after commit")
        return result

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        client,
        "resolve_uuid_bridge",
        lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(
                UUID_A, machine="local-box", project="demo", registered=False, managed_id="bridge-a",
            ),
            "resolved_host": None,
            "local": True,
            "complete": True,
            "complete_strict": True,
        },
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    custody_calls = 0
    orig_custody = cli._verify_caller_custody

    def counting_custody() -> str | None:
        nonlocal custody_calls
        custody_calls += 1
        return orig_custody()

    monkeypatch.setattr(cli, "_verify_caller_custody", counting_custody)

    # Attempt 1: worktree lookup times out -> commits with caller_id=None, loses response.
    monkeypatch.setattr(cli, "_worktrees_get", cli._ORIGINAL_WORKTREES_GET)
    monkeypatch.setattr(shutil, "which", lambda _name: "agent-worktrees")
    monkeypatch.setattr(
        provider_process,
        "run_captured",
        lambda argv, **_kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd=argv, timeout=8)),
    )
    with pytest.raises(SystemExit) as first_exc:
        cli.main(["--json", "send", UUID_A, "managed caller retry", "--key", "mgd-caller-k1"])
    assert first_exc.value.code == 70
    assert custody_calls == 1
    capsys.readouterr()

    # Attempt 2: worktree lookup recovers, yet pinned caller_id=None is reused so
    # duplicate detection returns duplicate instead of managed_message_key_conflict.
    monkeypatch.setattr(
        cli,
        "_worktrees_get",
        lambda k: "/work/wt-recovered" if k == "worktree-dir" else (
            "host/demo/wt-recovered" if k == "owner-ref" else None
        ),
    )
    cli.main(["--json", "send", UUID_A, "managed caller retry", "--key", "mgd-caller-k1"])
    second_out = json.loads(capsys.readouterr().out)
    assert second_out["outcome"] == "duplicate"
    assert custody_calls == 2
    assert len(tmp_db.execute_read("SELECT * FROM pending_prompts")) == 1


def test_remote_uuid_validates_expected_session_id_before_remote_admission(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _isolate_unmanaged(monkeypatch)
    client = SimpleNamespace(
        resolve_uuid_bridge=lambda _sid, **_kw: {
            "version": 1,
            "bridge": _row(UUID_A, host="host-b", machine="host-b", project="remote-proj"),
            "resolved_host": "host-b",
            "local": False,
            "complete": True,
            "complete_strict": True,
        },
        submit_remote_exact_live_prompt=lambda *_a, **_k: pytest.fail("must refuse expected_mismatch before remote admission"),
        submit_remote_native_prompt=lambda *_a, **_k: pytest.fail("must refuse expected_mismatch before remote admission"),
    )
    monkeypatch.setattr(cli, "_get_client", lambda **_kw: client)

    with pytest.raises(SystemExit) as exc:
        cli.main([
            "--json", "send", UUID_A, "expect mismatch",
            "--expected-session-id", UUID_B,
        ])
    assert exc.value.code == 69
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "refused_unavailable"
    assert out["reason"] == "expected_mismatch"


def test_legacy_fallback_distinguishes_multi_env_local_aliases_and_requires_retained_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fresh_snap() -> dict[str, Any]:
        return {
            "availability": "available",
            "state": "within_budget",
            "health": "healthy",
            "age_seconds": 1.0,
            "budget_s": 60.0,
        }

    def fresh_sources() -> dict[str, Any]:
        return {
            "managed": fresh_snap(),
            "session_host": fresh_snap(),
            "standalone_session_host": fresh_snap(),
            "extension": fresh_snap(),
            "worktrees": {
                "completeness": "complete",
                "freshness": "fresh",
                "sources": {"demo": fresh_snap()},
            },
        }

    client = BridgeClient("http://fixture", token="fixture")
    queried_hosts: list[str] = []

    def request_multi_env(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        params = kwargs.get("params") or {}
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_inventory": 3, "bridge_fleet": 1},
            }
        if path == "/api/v1/machines":
            return {
                "machines": [
                    {
                        "key": "dual-box",
                        "is_local": True,
                        "local_platform": "windows",
                        "ssh_environments": [
                            {"name": "windows", "alias": "dual-box-win"},
                            {"name": "linux", "alias": "dual-box-wsl"},
                        ],
                    }
                ],
                "topology_errors": [],
            }
        if path == "/api/v1/bridges":
            if params.get("local_only") == "true":
                ver = 3 if params.get("include_retained_managed") == "true" else 2
                return {
                    "version": 1,
                    "identity_version": ver,
                    "host": "dual-box",
                    "complete": True,
                    "complete_strict": True,
                    "source_freshness_version": 1,
                    "freshness_sample_offset_s": 0.0,
                    "sources": fresh_sources(),
                    "bridges": [_row(UUID_A, machine="dual-box", worktree_id="wt-win")],
                }
            if params.get("fleet") == "true":
                return {
                    "version": 1,
                    "identity_version": 2,
                    "complete": True,
                    "complete_strict": True,
                    "sources": {
                        "hosts": {
                            "dual-box-win": {"availability": "available", "complete": True},
                            "dual-box-wsl": {"availability": "available", "complete": True},
                        }
                    },
                    "bridges": [],
                }
            if params.get("hosts") == "dual-box-wsl":
                queried_hosts.append("dual-box-wsl")
                return {
                    "version": 1,
                    "identity_version": 2,
                    "complete": True,
                    "complete_strict": True,
                    "sources": {
                        "hosts": {
                            "dual-box-wsl": {
                                "availability": "available",
                                "complete": True,
                                "source_freshness_version": 1,
                                "freshness_sample_offset_s": 0.0,
                                "sources": fresh_sources(),
                            }
                        }
                    },
                    "bridges": [_row(UUID_A, host="dual-box-wsl", machine="dual-box-wsl", worktree_id="wt-wsl")],
                }
        raise AssertionError(f"unexpected request {method} {path} {params}")

    monkeypatch.setattr(client, "_request", request_multi_env)
    # The WSL sibling environment on the same machine must NOT be skipped as local:
    # querying it surfaces the duplicate UUID as 409 ambiguity!
    with pytest.raises(BridgeClientError) as ambig:
        client.resolve_uuid_bridge(UUID_A)
    assert queried_hosts == ["dual-box-wsl"]
    assert ambig.value.status == 409
    assert isinstance(ambig.value.detail, dict)
    assert ambig.value.detail["reason"] == "ambiguous_bridge_selector"

    # When only v2 (no retained-anchor coverage) is available on an older peer,
    # legacy fallback returns 503 bridge_inventory_incomplete rather than false uniqueness.
    def request_v2_only(method: str, path: str, body: Any = None, **kwargs: Any) -> Any:
        params = kwargs.get("params") or {}
        if path == "/health":
            return {
                "protocol_version": HTTP_PROTOCOL_VERSION,
                "min_protocol_version": 1,
                "capabilities": {"bridge_inventory": 2, "bridge_fleet": 1},
            }
        if path == "/api/v1/machines":
            return {"machines": [], "topology_errors": []}
        if path == "/api/v1/bridges":
            if params.get("local_only") == "true":
                return {
                    "version": 1,
                    "identity_version": 2,
                    "host": "local-box",
                    "complete": True,
                    "complete_strict": True,
                    "source_freshness_version": 1,
                    "freshness_sample_offset_s": 0.0,
                    "sources": fresh_sources(),
                    "bridges": [_row(UUID_A, machine="local-box")],
                }
            if params.get("fleet") == "true":
                return {
                    "version": 1,
                    "identity_version": 2,
                    "complete": True,
                    "complete_strict": True,
                    "sources": {
                        "hosts": {"local-box": {"availability": "available", "complete": True}}
                    },
                    "bridges": [_row(UUID_A, host="local-box", machine="local-box")],
                }
        raise AssertionError(f"unexpected request {method} {path} {params}")

    monkeypatch.setattr(client, "_request", request_v2_only)
    with pytest.raises(BridgeClientError) as no_retained:
        client.resolve_uuid_bridge(UUID_A)
    assert no_retained.value.status == 503
    assert isinstance(no_retained.value.detail, dict)
    assert no_retained.value.detail["reason"] == "bridge_inventory_incomplete"






