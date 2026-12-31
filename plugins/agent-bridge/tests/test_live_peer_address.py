"""Qualified peer routes preserve host/project ownership and call/response."""

from __future__ import annotations

import argparse
import asyncio
import time
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from ssh_manager import CarrierRemoteError, Envelope, EnvelopeType

from agent_bridge import __main__ as cli_module
from agent_bridge.client import BridgeClient, BridgeClientError
from agent_bridge.db import Database
from agent_bridge.events import EventLog
from agent_bridge.live_peer_address import LivePeerAddress
from agent_bridge.live_representation import LiveEventStore, TurnReply
from agent_bridge.remote_operations import CarrierRequestRouter, RemoteOperationService
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION, HTTP_PROTOCOL_MIN_SUPPORTED
from agent_bridge.routes import live_sessions, remote


# The CLI facade forwards private entrypoints and monkeypatches to their owners.
cli: Any = cli_module


class _HttpClient(BridgeClient):
    def __init__(self, app: FastAPI) -> None:
        super().__init__("http://testserver", "fixture-token", connect_grace=0)
        self.http = TestClient(app)

    def _request(
        self, method: str, path: str, data: dict[str, Any] | None = None, *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        request_timeout: float | None = None, allow_retry: bool = True,
        _endpoint: str | None = None,
    ) -> dict[str, Any]:
        assert _endpoint in (None, self._base)
        response = self.http.request(method, path, json=data, params=params)
        if response.status_code >= 400:
            raise BridgeClientError(response.status_code, response.json().get("detail"))
        return cast(dict[str, Any], response.json())


def _bridge(
    db: Database, *, protocol_version: int = HTTP_PROTOCOL_VERSION,
) -> tuple[FastAPI, _HttpClient]:
    app = FastAPI()
    app.state.db = db
    app.state.live_event_store = LiveEventStore()
    app.state.protocol_version = protocol_version
    app.include_router(live_sessions.router)
    app.include_router(remote.router)

    @app.get("/health")
    def health() -> dict[str, int]:
        return {"protocol_version": app.state.protocol_version,
                "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED}

    return app, _HttpClient(app)


def _register(
    db: Database, sid: str, machine: str | None, project: str | None = "project-a",
    worktree: str | None = "wt-a", *, now: float | None = None,
) -> None:
    assert db.register_live_session(
        sid, machine=machine, cwd=None, worktree_id=worktree, repo=project,
        branch=None, pid=None, role=None, now=now if now is not None else time.time(),
    ) == "live"


@pytest.mark.parametrize("project", ["project-a", "owner/repo"])
def test_qualified_handle_survives_turnover_and_database_reopen(
    tmp_path: Path, project: str,
) -> None:
    path = tmp_path / "bridge.db"
    db = Database(path)
    try:
        _register(db, "old", "host-a", project=project)
        _register(db, "new", "host-a", project=project, now=time.time() + 1)
        _register(db, "other-project", "host-a", project="project-b", now=time.time() + 2)
        _register(db, "other-machine", "host-b", project=project, now=time.time() + 3)
        assert cast(dict[str, Any], db.resolve_live_session(
            f"live:host-a:{project}:wt-a", now=time.time(),
        ))["session_id"] == "new"
    finally:
        db.close()
    db = Database(path)
    try:
        assert cast(dict[str, Any], db.resolve_live_session(
            f"live:host-a:{project}:wt-a", now=time.time(),
        ))["session_id"] == "new"
        assert db.resolve_live_session("live:host-a:missing:wt-a", now=time.time()) is None
        assert db.resolve_live_session(f"live:host-a:{project}:wt-a", now=time.time() + 3600) is None
    finally:
        db.close()


@pytest.mark.parametrize("handle", [
    "live:host:project:wt", "live:host", "live:host:project:wt:extra",
])
def test_exact_live_namespace_session_ids_keep_precedence_through_http_and_cli(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    handle: str,
) -> None:
    _register(tmp_db, handle, "other-host", project="other-project", worktree="exact-wt")
    _register(tmp_db, "qualified-peer", "host", project="project", worktree="wt")
    assert cast(dict[str, Any], tmp_db.resolve_live_session(
        handle, now=time.time(),
    ))["session_id"] == handle
    _app, client = _bridge(tmp_db)
    assert client.resolve_live_session(handle)["session_id"] == handle
    monkeypatch.setattr(cli, "_get_client", lambda: client)
    monkeypatch.setattr(cli, "_live_reply_to", lambda _: None)
    monkeypatch.setattr(cli, "_live_sender_label", lambda _: "sender")
    monkeypatch.setattr(cli, "_resolve_target", lambda *_a, **_k: pytest.fail("agent fallback"))
    cli._cmd_send(argparse.Namespace(target=handle, prompt="exact recipient", no_wait=True, json=True))
    assert json.loads(capsys.readouterr().out)["target"] == handle
    assert tmp_db.list_pending_live_messages(handle)[0]["body"] == "exact recipient"
    assert tmp_db.list_pending_live_messages("qualified-peer") == []


@pytest.mark.parametrize("handle", [
    "live:", "live:a:b", "live:a:b:c:d", "live:a:b:../c", "live:a/b:c:d",
    "live:a:b:c/d", "live:a:/b:c", "live:a:b/:c", "live:a:b//c:d", "live:a:b/../c:d",
])
def test_invalid_explicit_address_never_spawns(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], handle: str,
) -> None:
    monkeypatch.setattr(cli, "_get_client", lambda: SimpleNamespace(resolve_live_session=lambda _: None))
    monkeypatch.setattr(cli, "_resolve_target", lambda *_a, **_k: pytest.fail("agent fallback"))
    with pytest.raises(SystemExit) as refused:
        cli._cmd_send(argparse.Namespace(target=handle, prompt="hello", json=False))
    assert refused.value.code == 69
    assert "peer address" in capsys.readouterr().err


@pytest.mark.guard
def test_unavailable_explicit_address_never_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(*_a: Any, **_k: Any) -> Any:
        raise BridgeClientError(404, "no live session for handle")

    client = SimpleNamespace(resolve_live_session=lambda _: {}, send_remote_live_message=unavailable)
    monkeypatch.setattr(cli, "_get_client", lambda: client)
    monkeypatch.setattr(cli, "_live_reply_to", lambda _: "live:host-a:project-a:wt-a")
    monkeypatch.setattr(cli, "_live_sender_label", lambda _: "wt-a")
    monkeypatch.setattr(cli, "_resolve_target", lambda *_a, **_k: pytest.fail("agent fallback"))
    with pytest.raises(SystemExit) as refused:
        cli._cmd_send(argparse.Namespace(target="live:host-b:project-a:wt-b", prompt="hello", json=False))
    assert refused.value.code == 69


@pytest.mark.parametrize("idempotency_key", [pytest.param(None, marks=pytest.mark.guard), "peer-call-1"])
@pytest.mark.parametrize("project", ["project-a", "owner/repo"])
@pytest.mark.parametrize("logical_siblings", [False, True])
@pytest.mark.parametrize("caller_qualified", [True, False])
@pytest.mark.parametrize("reply_timeout", [0.0, 0.25, 2.0, 600.0])
def test_two_bridge_call_and_reverse_reply_preserve_addresses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    idempotency_key: str | None, project: str, logical_siblings: bool, caller_qualified: bool,
    reply_timeout: float,
) -> None:
    machine_a, machine_b = "host-a", "host-b"
    if logical_siblings:
        from agent_bridge.topology import parse_machines_yaml

        machines = parse_machines_yaml({"machines": {"desk": {
            "ssh": {"environments": [
                {"name": "windows", "alias": "desk-win", "shell": "pwsh"},
                {"name": "wsl", "alias": "desk-ubuntu", "shell": "bash"},
            ]},
        }}}, normalize=True)
        machine_a, machine_b = machines
        assert machines[machine_a].physical_host == machines[machine_b].physical_host
    a_db, b_db = Database(tmp_path / "a.db"), Database(tmp_path / "b.db")
    try:
        a_app, a_client = _bridge(a_db)
        b_app, b_client = _bridge(b_db)
        _register(a_db, "a-old", machine_a if caller_qualified else None,
                  project=project if caller_qualified else None,
                  worktree="wt-a" if caller_qualified else None)
        _register(b_db, "b-current", machine_b, project=project, worktree="wt-b")
        _register(a_db, "a-other-machine", "host-c", project=project, now=time.time() + 3)
        _register(b_db, "b-other-project", machine_b, project="project-b",
                  worktree="wt-b", now=time.time() + 3)
        _register(b_db, "b-colliding-source-handle", machine_b, project=project,
                  worktree="wt-a", now=time.time() + 3)

        class Carrier:
            def __init__(self, client: BridgeClient) -> None:
                self.router = CarrierRequestRouter(lambda: client)

            async def request(self, payload: dict[str, Any], **_kwargs: Any) -> Envelope:
                result = cast(Envelope, await self.router(
                    Envelope(EnvelopeType.REQUEST, payload=payload),
                ))
                if result.type is EnvelopeType.ERROR:
                    raise CarrierRemoteError(result.payload)
                assert result.type is EnvelopeType.RESPONSE, result.payload
                return result

        for app, client, host, target_client in (
            (a_app, a_client, machine_b, b_client), (b_app, b_client, machine_a, a_client),
        ):
            service = RemoteOperationService(cast(Any, SimpleNamespace()))
            carrier = Carrier(target_client)

            async def lease(
                requested_host: str, *, expected_host: str = host, carrier: Carrier = carrier,
            ) -> SimpleNamespace:
                assert requested_host == expected_host
                return SimpleNamespace(carrier=carrier, release=_release)

            monkeypatch.setattr(service, "_lease", lease)
            app.state.remote_operations = service

        original_wait = cast(
            Callable[..., Awaitable[TurnReply]], getattr(live_sessions, "await_turn_reply"),
        )

        async def reply(
            log: EventLog, *, after: int, timeout: float, message_id: int,
        ) -> TurnReply:
            for app, db, client in ((a_app, a_db, a_client), (b_app, b_db, b_client)):
                for sid in ("a-old", "a-new", "b-current"):
                    if app.state.live_event_store.get(sid) is not log:
                        continue
                    consumed = await asyncio.to_thread(
                        client.http.post, f"/api/v1/live-sessions/{sid}/events",
                        json={"events": [{
                            "type": "user.message",
                            "data": {"source": "agent-bridge", "content": "Message from peer",
                                     "transformedContent":
                                     f'<agent-message from="peer" msg-id="{message_id}">call</agent-message>'},
                        }]},
                    )
                    assert consumed.status_code == 200, consumed.text
                    assert cast(dict[str, Any], db.live_message_receipt(
                        sid, message_id,
                    ))["stage"] == "consumed"
                    break
                else:
                    continue
                break
            else:
                raise AssertionError("reply log does not belong to a fixture recipient")
            log.append("agent_message", {"text": "peer response"})
            log.append("turn_complete", {"stop_reason": "end_turn"})
            return await original_wait(log, after=after, timeout=timeout, message_id=message_id)

        monkeypatch.setattr(live_sessions, "await_turn_reply", reply)
        monkeypatch.setattr(cli, "_get_client", lambda: a_client)
        monkeypatch.setattr(cli, "_live_sender_label", lambda _: "wt-a")
        monkeypatch.setattr(cli, "_worktrees_get", lambda _: "/fixture/wt-a")
        monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "a-old")
        args = argparse.Namespace(
            target=f"live:{machine_b}:{project}:wt-b", prompt="call", json=True,
            no_wait=False, wait_reply=True, reply_timeout=reply_timeout, idempotency_key=idempotency_key,
        )
        assert a_client.resolve_remote_live_session(machine_b, args.target)["session_id"] == "b-current"
        cli._cmd_send(args)
        output = capsys.readouterr().out
        fixture_path = (Path(__file__).parents[1] / "contract" / "fixtures" / "http"
                        / "current" / "remote-peer-generation-35.json")
        expected = json.loads(fixture_path.read_text(encoding="utf-8"))["response"]
        observed = json.loads(output)
        if reply_timeout == 0:
            expected = {**expected, "replied": False, "reply": None, "stop_reason": None}
        assert {key: observed[key] for key in expected} == expected
        assert observed["receipt"]["stage"] == "consumed"
        assert observed["reply_correlation"] == "post_consumption_turn"
        assert b_db.list_pending_live_messages("b-current") == []
        received = b_db.execute_read(
            "SELECT * FROM live_messages WHERE session_id=? ORDER BY id", ("b-current",),
        )
        if not caller_qualified:
            assert received[0]["reply_to"] is None
            assert b_db.list_pending_live_messages("b-colliding-source-handle") == []
            return
        assert received[0]["reply_to"] == f"live:{machine_a}:{project}:wt-a"
        assert b_db.list_pending_live_messages("b-other-project") == []
        _register(a_db, "a-new", machine_a, project=project, now=time.time() + 1)
        monkeypatch.setattr(cli, "_get_client", lambda: b_client)
        monkeypatch.setattr(cli, "_live_sender_label", lambda _: "wt-b")
        monkeypatch.setattr(cli, "_worktrees_get", lambda _: "/fixture/wt-b")
        monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "b-current")
        args.target, args.prompt = received[0]["reply_to"], "reverse reply"
        cli._cmd_send(args)
        output = capsys.readouterr().out
        reverse = json.loads(output)
        assert reverse["replied"] is (reply_timeout > 0)
        assert reverse["reply"] == ("peer response" if reply_timeout > 0 else None)
        assert a_db.list_pending_live_messages("a-old") == []
        assert a_db.list_pending_live_messages("a-other-machine") == []
        assert a_db.list_pending_live_messages("a-new") == []
        assert a_db.execute_read(
            "SELECT body FROM live_messages WHERE session_id=?", ("a-new",),
        )[0]["body"] == "reverse reply"
        if idempotency_key:
            cli._cmd_send(args)
            assert len(a_db.execute_read(
                "SELECT id FROM live_messages WHERE session_id=?", ("a-new",),
            )) == 1
        args.expected_session_id, args.idempotency_key = "a-old", None
        with pytest.raises(SystemExit) as refused:
            cli._cmd_send(args)
        assert refused.value.code == 69
        assert len(a_db.execute_read(
            "SELECT id FROM live_messages WHERE session_id=?", ("a-new",),
        )) == 1
        args.expected_session_id = None
        args.no_wait, args.reply_timeout, args.prompt = True, 0, "no-wait reply"
        monkeypatch.setattr(live_sessions, "await_turn_reply", lambda *_a, **_k: pytest.fail("no-wait"))
        cli._cmd_send(args)
        received = a_db.execute_read(
            "SELECT * FROM live_messages WHERE session_id=? ORDER BY id", ("a-new",),
        )
        assert len(received) == 2 and received[-1]["body"] == "no-wait reply"
        assert a_db.list_pending_live_messages("a-new")[0]["body"] == "no-wait reply"
    finally:
        a_db.close()
        b_db.close()


async def _release() -> None:
    pass


@pytest.mark.guard
def test_qualified_peer_default_does_not_wait_for_a_reply() -> None:
    from agent_bridge.live_peer_address import send_remote_peer

    calls: list[dict[str, Any]] = []

    def send(*_a: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        return {"message_id": 1}

    client = cast(BridgeClient, SimpleNamespace(send_remote_live_message=send))
    result = send_remote_peer(
        client, argparse.Namespace(no_wait=False),
        cast(LivePeerAddress, LivePeerAddress.parse("live:host-b:project-a:wt-b")),
        sender="peer", reply_to=None, kind="prompt", delivery="steer", prompt="hello",
    )
    assert result["message_id"] == 1
    assert calls[0]["wait"] is False


@pytest.mark.guard
@pytest.mark.parametrize("reply_timeout", [0.0, 0.05])
def test_remote_cli_zero_and_fractional_waits_return_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    reply_timeout: float,
) -> None:
    source, hosting = Database(tmp_path / "source.db"), Database(tmp_path / "hosting.db")
    try:
        _register(hosting, "recipient", "host-b", worktree="wt-b")
        source_app, source_client = _bridge(source)
        _hosting_app, hosting_client = _bridge(hosting)
        packets = _route_through_versioned_carrier(source_app, hosting_client, 5)
        monkeypatch.setattr(cli, "_get_client", lambda: source_client)
        monkeypatch.setattr(cli, "_live_sender_label", lambda _: "peer")
        monkeypatch.setattr(cli, "_live_reply_to", lambda _: "live:host-a:project-a:wt-a")
        cli._cmd_send(argparse.Namespace(
            target="live:host-b:project-a:wt-b", prompt="hello", json=True,
            no_wait=False, wait_reply=True, reply_timeout=reply_timeout,
        ))
        result = json.loads(capsys.readouterr().out)
        assert result["accepted"] is True and result["replied"] is False
        assert result["receipt"]["stage"] == "admitted"
        assert hosting.list_pending_live_messages("recipient")[0]["id"] == result["message_id"]
        assert packets[0]["wait_timeout"] == reply_timeout
        assert packets[0]["version"] == 5
        if reply_timeout == 0:
            fixture_path = (Path(__file__).parents[1] / "contract" / "fixtures" / "http"
                            / "current" / "remote-zero-reply-generation-39.json")
            expected = json.loads(fixture_path.read_text(encoding="utf-8"))["response"]
            assert {key: result[key] for key in expected} == expected
    finally:
        source.close()
        hosting.close()


@pytest.mark.guard
@pytest.mark.parametrize("timeout", [-0.1, -1.0, 601.0, float("nan"), float("inf")])
def test_remote_client_invalid_reply_timeout_never_submits(
    monkeypatch: pytest.MonkeyPatch, timeout: float,
) -> None:
    client = BridgeClient("http://testserver", "fixture-token", connect_grace=0)
    monkeypatch.setattr(client, "_request", lambda *_a, **_k: pytest.fail("invalid input reached HTTP"))
    with pytest.raises(BridgeClientError) as refused:
        client.send_remote_live_message(
            "host-b", "live:host-b:project-a:wt-b", sender="peer", message="hello",
            wait=True, wait_timeout=timeout, qualified_peer=True,
        )
    assert refused.value.status == 422


@pytest.mark.guard
@pytest.mark.parametrize("timeout", [0.0, 0.25, 600.0])
def test_remote_wait_validator_matches_local_numeric_bounds(timeout: float) -> None:
    from agent_bridge.live_peer_address import peer_wait_timeout
    from agent_bridge.live_message_models import validate_live_reply_timeout

    assert peer_wait_timeout(timeout) == validate_live_reply_timeout(timeout)


@pytest.mark.guard
@pytest.mark.parametrize("timeout", [-0.1, 601.0, float("nan"), float("inf"), None, True])
def test_remote_carrier_invalid_reply_timeout_never_resolves(timeout: float | None) -> None:
    client = cast(BridgeClient, SimpleNamespace(
        daemon_supports=lambda _: True,
        resolve_live_session=lambda *_a, **_k: pytest.fail("invalid wait reached recipient resolution"),
    ))
    router = CarrierRequestRouter(lambda: client)
    response = cast(Envelope, asyncio.run(router(Envelope(EnvelopeType.REQUEST, payload={
        "version": 5, "operation": "live_session.send",
        "target": "live:host-b:project-a:wt-b", "sender": "peer", "message": "hello",
        "wait": True, "wait_timeout": timeout, "qualified_peer": True,
    }))))
    assert response.type is EnvelopeType.ERROR
    assert response.payload["code"] == "invalid_request"


@pytest.mark.parametrize(("wait", "version"), [(False, 4), (True, 5)])
@pytest.mark.guard
@pytest.mark.asyncio
async def test_remote_receipt_wait_selects_its_carrier_version(wait: bool, version: int) -> None:
    requests: list[dict[str, Any]] = []

    class Carrier:
        async def request(self, payload: dict[str, Any], **_kwargs: Any) -> Envelope:
            requests.append(payload)
            return Envelope(EnvelopeType.RESPONSE, payload={"result": {"message_id": 1}})

    service = RemoteOperationService(cast(Any, SimpleNamespace()))

    async def lease(_host: str) -> SimpleNamespace:
        return SimpleNamespace(carrier=Carrier(), release=_release)

    cast(Any, service)._lease = lease
    await service.send_live_message(
        "host-b", "live:host-b:project-a:wt-b", sender="peer", message="hello",
        kind="prompt", wait=wait, qualified_peer=True,
    )
    assert requests[0]["version"] == version
    if wait:
        fixture_path = (Path(__file__).parents[1] / "contract" / "fixtures" / "http"
                        / "current" / "remote-message-receipt-generation-39.json")
        expected = json.loads(fixture_path.read_text(encoding="utf-8"))["request"]
        assert {key: requests[0][key] for key in expected} == expected


@pytest.mark.asyncio
@pytest.mark.guard
async def test_old_carrier_refuses_receipt_wait_before_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.remote_operations._REMOTE_OPERATION_VERSIONS", {1, 2, 3, 4})
    router = CarrierRequestRouter(lambda: pytest.fail("legacy carrier must not deliver"))
    response = cast(Envelope, await router(Envelope(EnvelopeType.REQUEST, payload={
        "version": 5, "operation": "live_session.send",
        "target": "live:host-b:project-a:wt-b", "sender": "peer", "message": "hello",
        "qualified_peer": True, "wait": True,
    })))
    assert response.type is EnvelopeType.ERROR
    assert response.payload["code"] == "unsupported_version"


@pytest.mark.guard
def test_old_carrier_rejects_new_contract_before_delivery() -> None:
    router = CarrierRequestRouter(lambda: pytest.fail("client must not be reached"))
    response = cast(Envelope, asyncio.run(router(Envelope(EnvelopeType.REQUEST, payload={
        "version": 3, "operation": "live_session.send",
        "target": "live:host-b:project-a:wt-b", "sender": "peer", "message": "hello",
        "qualified_peer": True,
    }))))
    assert response.type is EnvelopeType.ERROR
    assert response.payload["code"] == "unsupported_version"


def test_old_hosting_bridge_rejects_reply_contract_before_delivery() -> None:
    client = cast(BridgeClient, SimpleNamespace(
        daemon_supports=lambda _: False,
        resolve_live_session=lambda _: pytest.fail("must not resolve on unsupported daemon"),
    ))
    response = cast(Envelope, asyncio.run(CarrierRequestRouter(lambda: client)(
        Envelope(EnvelopeType.REQUEST, payload={
            "version": 4, "operation": "live_session.send", "target": "live:host-b:project-a:wt-b",
            "sender": "peer", "message": "hello",
            "qualified_peer": True,
        }),
    )))
    assert response.type is EnvelopeType.ERROR
    assert response.payload["code"] == "unsupported_version"
    assert "HTTP protocol 35" in response.payload["message"]


def test_old_local_bridge_refuses_qualified_lookup_before_http() -> None:
    client = BridgeClient.__new__(BridgeClient)
    cast(Any, client).daemon_supports = lambda _: False
    cast(Any, client)._request = lambda *_a, **_k: pytest.fail("HTTP must not be reached")
    with pytest.raises(BridgeClientError) as refused:
        client.resolve_live_session("live:host-a:project-a:wt-a", qualified_peer=True)
    assert refused.value.status == 426
    assert "HTTP protocol 35" in str(refused.value)


@pytest.mark.parametrize("handle", ["live:host", "live:host:project:wt", "live:host:project:wt:extra"])
def test_old_http_bridge_exact_lookup_precedes_capability_check(handle: str) -> None:
    client = BridgeClient.__new__(BridgeClient)
    cast(Any, client).daemon_supports = lambda _: pytest.fail("an exact lookup needs no new capability")
    cast(Any, client)._request = lambda *_a, **_k: {"session_id": handle}
    assert client.resolve_live_session(handle)["session_id"] == handle


def test_missing_live_handle_checks_old_http_capability_only_after_404() -> None:
    client = BridgeClient.__new__(BridgeClient)
    queried: list[bool] = []

    def request(*_a: Any, **_k: Any) -> Any:
        queried.append(True)
        raise BridgeClientError(404, "not found")

    cast(Any, client)._request = request
    cast(Any, client).daemon_supports = lambda _: False if queried else pytest.fail("must query first")
    with pytest.raises(BridgeClientError) as refused:
        client.resolve_live_session("live:host:project:wt")
    assert refused.value.status == 426 and queried == [True]
    assert "HTTP protocol 35" in str(refused.value)


@pytest.mark.parametrize("operation", ["resolve", "send"])
def test_remote_peer_capability_diagnostic_matches_current_floor(operation: str) -> None:
    client = BridgeClient.__new__(BridgeClient)
    cast(Any, client)._require_remote_operations = lambda: None
    cast(Any, client)._require_remote_commands = lambda: None
    cast(Any, client).daemon_supports = lambda _: False
    cast(Any, client)._request = lambda *_a, **_k: pytest.fail("HTTP must not be reached")
    with pytest.raises(BridgeClientError) as refused:
        if operation == "resolve":
            client.resolve_remote_live_session(
                "host", "live:host:project:wt", qualified_peer=True,
            )
        else:
            client.send_remote_live_message(
                "host", "live:host:project:wt", sender="caller",
                message="hello", qualified_peer=True,
            )
    assert refused.value.status == 426
    assert "HTTP protocol 35" in str(refused.value)


def _route_through_versioned_carrier(
    app: FastAPI, hosting_client: BridgeClient, carrier_version: int,
) -> list[dict[str, Any]]:
    packets: list[dict[str, Any]] = []

    class Carrier:
        async def request(self, payload: dict[str, Any], **_kwargs: Any) -> Envelope:
            packets.append(dict(payload))
            if payload["version"] > carrier_version:
                raise CarrierRemoteError({
                    "code": "unsupported_version", "message": "carrier version unsupported",
                })
            result = cast(Envelope, await CarrierRequestRouter(lambda: hosting_client)(
                Envelope(EnvelopeType.REQUEST, payload=payload),
            ))
            if result.type is EnvelopeType.ERROR:
                raise CarrierRemoteError(result.payload)
            return result

    service = RemoteOperationService(cast(Any, SimpleNamespace()))

    async def lease(_host: str) -> SimpleNamespace:
        return SimpleNamespace(carrier=Carrier(), release=_release)

    cast(Any, service)._lease = lease
    app.state.remote_operations = service
    return packets


@pytest.mark.parametrize("wait", [False, True])
@pytest.mark.parametrize("source_version", [35, HTTP_PROTOCOL_VERSION])
@pytest.mark.parametrize("hosting_version", [35, HTTP_PROTOCOL_VERSION])
@pytest.mark.parametrize("carrier_version", [4, 5])
@pytest.mark.guard
def test_receipt_wait_skew_refuses_before_remote_admission(
    tmp_path: Path, wait: bool, source_version: int, hosting_version: int, carrier_version: int,
) -> None:
    source, hosting = Database(tmp_path / "source.db"), Database(tmp_path / "hosting.db")
    try:
        _register(hosting, "recipient", "host-b", worktree="wt-b")
        source_app, source_client = _bridge(source, protocol_version=source_version)
        _hosting_app, hosting_client = _bridge(hosting, protocol_version=hosting_version)
        packets = _route_through_versioned_carrier(source_app, hosting_client, carrier_version)
        supported = not wait or (
            source_version >= HTTP_PROTOCOL_VERSION
            and hosting_version >= HTTP_PROTOCOL_VERSION and carrier_version >= 5
        )

        def send() -> dict[str, Any]:
            return source_client.send_remote_live_message(
                "host-b", "live:host-b:project-a:wt-b", sender="peer", message="hello",
                wait=wait, wait_timeout=1.0, qualified_peer=True,
            )

        if not supported:
            with pytest.raises(BridgeClientError) as refused:
                send()
            assert refused.value.status == 426
            assert hosting.list_pending_live_messages("recipient") == []
            if source_version < HTTP_PROTOCOL_VERSION:
                assert packets == []
            else:
                assert packets[0]["version"] == 5
        else:
            result = send()
            assert result["message_id"] == 1 and result["replied"] is False
            assert len(hosting.list_pending_live_messages("recipient")) == 1
            assert packets[0]["version"] == (5 if wait else 4)
    finally:
        source.close()
        hosting.close()


@pytest.mark.parametrize("handle", ["live:host", "live:host:project:wt", "live:host:project:wt:extra"])
@pytest.mark.parametrize("carrier_version", [3, 4])
@pytest.mark.parametrize("hosting_version", [32, 35])
def test_remote_exact_ids_keep_legacy_carrier_and_http_compatibility(
    tmp_path: Path, handle: str, carrier_version: int, hosting_version: int,
) -> None:
    source, hosting = Database(tmp_path / "source.db"), Database(tmp_path / "hosting.db")
    try:
        _register(hosting, handle, "host", project="other-project", worktree="exact-wt")
        _register(hosting, "qualified-peer", "host", project="project", worktree="wt")
        source_app, source_client = _bridge(source)
        _hosting_app, hosting_client = _bridge(hosting)
        cast(Any, hosting_client).daemon_supports = lambda version: version <= hosting_version
        packets = _route_through_versioned_carrier(source_app, hosting_client, carrier_version)
        assert source_client.resolve_remote_live_session("host", handle)["session_id"] == handle
        result = source_client.send_remote_live_message(
            "host", handle, sender="peer", message="legacy exact",
        )
        assert result["session_id"] == handle
        assert all(packet["version"] <= 3 for packet in packets)
        assert hosting.list_pending_live_messages(handle)[0]["body"] == "legacy exact"
        assert hosting.list_pending_live_messages("qualified-peer") == []
    finally:
        source.close()
        hosting.close()


@pytest.mark.parametrize("carrier_version,hosting_version", [(3, 35), (4, 32), (4, 35)])
def test_explicit_remote_qualified_mode_is_fenced_and_cannot_hit_a_colliding_exact_id(
    tmp_path: Path, carrier_version: int, hosting_version: int,
) -> None:
    source, hosting = Database(tmp_path / "source.db"), Database(tmp_path / "hosting.db")
    address = "live:host:project:wt"
    try:
        _register(hosting, address, "host", project="other-project", worktree="exact-wt")
        _register(hosting, "qualified-peer", "host", project="project", worktree="wt")
        source_app, source_client = _bridge(source)
        _hosting_app, hosting_client = _bridge(hosting)
        cast(Any, hosting_client).daemon_supports = lambda version: version <= hosting_version
        packets = _route_through_versioned_carrier(source_app, hosting_client, carrier_version)
        if carrier_version == 4 and hosting_version == 35:
            result = source_client.send_remote_live_message(
                "host", address, sender="peer", message="qualified", qualified_peer=True,
            )
            assert result["session_id"] == "qualified-peer"
            assert hosting.list_pending_live_messages("qualified-peer")[0]["body"] == "qualified"
        else:
            with pytest.raises(BridgeClientError) as refused:
                source_client.send_remote_live_message(
                    "host", address, sender="peer", message="qualified", qualified_peer=True,
                )
            assert refused.value.status == 426
            assert hosting.list_pending_live_messages("qualified-peer") == []
        assert packets and all(packet["version"] == 4 for packet in packets)
        assert hosting.list_pending_live_messages(address) == []
    finally:
        source.close()
        hosting.close()


@pytest.mark.parametrize(
    "row,expected",
    [
        ({"machine": "host-a", "repo": "proj", "worktree_id": "wt", "status": "live", "liveness": "fresh"},
         "live:host-a:proj:wt"),
        ({"machine": "host-a", "repo": "proj", "worktree_id": "wt", "status": "expired", "liveness": "expired"},
         None),
        ({"machine": "host-a", "repo": "proj", "worktree_id": "wt", "status": "wedged", "liveness": "wedged"},
         None),
        ({"machine": "host-a", "repo": "proj", "worktree_id": "wt", "status": "live", "liveness": "stale"},
         None),
        ({"machine": "host-a", "repo": "proj", "worktree_id": "wt", "status": "taken-over"},
         None),
        ({"machine": "host-a", "repo": "proj", "worktree_id": "wt", "status": "live",
          "liveness": "idle", "updated_at": time.time() - 600},
         None),
        ({"machine": "host-a", "repo": "proj", "worktree_id": "wt", "status": "live",
          "liveness": "idle", "updated_at": time.time()},
         "live:host-a:proj:wt"),
    ],
)
def test_non_routable_registration_rejected_for_reply_address(
    row: dict[str, Any], expected: str | None,
) -> None:
    parsed = LivePeerAddress.from_registration(row)
    assert (str(parsed) if parsed is not None else None) == expected


def test_keyed_remote_retry_preserves_reply_to_decision_across_freshness_transitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    source, hosting = Database(tmp_path / "source.db"), Database(tmp_path / "hosting.db")
    try:
        _register(hosting, "recipient", "host-b", worktree="wt-b")
        source_app, source_client = _bridge(source)
        source_app.state.resolver = SimpleNamespace(
            _local_machine=SimpleNamespace(key="host-a"), agents={},
        )
        _hosting_app, hosting_client = _bridge(hosting)
        _route_through_versioned_carrier(source_app, hosting_client, 5)
        monkeypatch.setattr(cli, "_get_client", lambda: source_client)
        monkeypatch.setattr(cli, "_live_sender_label", lambda _: "wt-a")

        # Transition 1: first send while unregistered -> reply_to omitted; retry after registering
        # with the same idempotency key reuses omission instead of raising HTTP 409 conflict.
        args1 = argparse.Namespace(
            target="live:host-b:project-a:wt-b",
            prompt="keyed transition 1",
            reply_to="live:host-a:project-a:wt-a",
            idempotency_key="key-unreg-to-reg",
            no_wait=True,
            json=True,
        )
        cli._cmd_send(args1)
        first = json.loads(capsys.readouterr().out)
        _register(source, "sender-live", "host-a", project="project-a", worktree="wt-a")
        cli._cmd_send(args1)
        retry1 = json.loads(capsys.readouterr().out)
        assert retry1["message_id"] == first["message_id"]
        assert retry1["duplicate"] is True

        # Transition 2: first send while freshly registered -> reply_to kept; retry after lease
        # expires with the same idempotency key reuses original reply_to without HTTP 409.
        args2 = argparse.Namespace(
            target="live:host-b:project-a:wt-b",
            prompt="keyed transition 2",
            reply_to="live:host-a:project-a:wt-a",
            idempotency_key="key-reg-to-expired",
            no_wait=True,
            json=True,
        )
        cli._cmd_send(args2)
        second = json.loads(capsys.readouterr().out)
        source.execute_write(
            "UPDATE live_sessions SET updated_at=? WHERE session_id=?",
            (time.time() - 600, "sender-live"),
        )
        cli._cmd_send(args2)
        retry2 = json.loads(capsys.readouterr().out)
        assert retry2["message_id"] == second["message_id"]
        assert retry2["duplicate"] is True

        # Transition 3: reusing the same idempotency_key with a DIFFERENT unregistered
        # local reply_to must be rejected (HTTP 409 idempotency_conflict), not treated
        # as a duplicate after both normalize to None.
        args_conflict = argparse.Namespace(
            target="live:host-b:project-a:wt-b",
            prompt="keyed transition 1",
            reply_to="live:host-a:project-a:wt-other-unregistered",
            idempotency_key="key-unreg-to-reg",
            no_wait=True,
            json=True,
        )
        with pytest.raises(BridgeClientError) as conflict:
            cli._cmd_send(args_conflict)
        assert conflict.value.status == 409
        assert isinstance(conflict.value.detail, dict)
        assert conflict.value.detail["code"] == "idempotency_conflict"

        # Unread owner cache (503 owner_source_unavailable) must omit local reply_to
        # rather than forwarding an unverified address.
        from agent_bridge.live_peer_address import verify_local_reply_to

        source_app.state.worktree_discovery_cache = SimpleNamespace(
            _refresh=SimpleNamespace(initialized=False),
            get_all=lambda: {},
        )
        eff, reason = verify_local_reply_to(
            source_app.state, "live:host-a:project-a:wt-never-seen", now=time.time(),
        )
        assert eff is None
        assert reason == "local_reply_to_unverified"

        # Transition 4 (automatic reply-to without --reply-to): fresh registration on
        # first attempt supplies qualified reply-to; after registration becomes stale,
        # unchanged keyed retry sends reply_to=None (reply_to_auto=True) and recovers
        # the original message as an idempotent duplicate (zero HTTP 409).
        source_app.state.worktree_discovery_cache = None
        _register(source, "sender-auto", "host-a", project="project-a", worktree="wt-auto")
        monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "sender-auto")
        monkeypatch.setattr(cli, "_worktrees_get", lambda _: "/fixture/wt-auto")
        args_auto = argparse.Namespace(
            target="live:host-b:project-a:wt-b",
            prompt="keyed auto fresh-to-stale",
            idempotency_key="key-auto-fresh-to-stale",
            no_wait=True,
            json=True,
        )
        cli._cmd_send(args_auto)
        auto_first = json.loads(capsys.readouterr().out)
        source.execute_write(
            "UPDATE live_sessions SET updated_at=? WHERE session_id=?",
            (time.time() - 600, "sender-auto"),
        )
        cli._cmd_send(args_auto)
        auto_retry = json.loads(capsys.readouterr().out)
        assert auto_retry["message_id"] == auto_first["message_id"]
        assert auto_retry["duplicate"] is True

        # Transition 5 (stale-to-fresh automatic keyed retry): first attempt while stale
        # forwards reply_to=None; after sender re-registers, retry still forwards None and
        # the human CLI output reports "(no reply-to:" rather than the newly computed address.
        args_auto2 = argparse.Namespace(
            target="live:host-b:project-a:wt-b",
            prompt="keyed auto stale-to-fresh",
            idempotency_key="key-auto-stale-to-fresh",
            no_wait=True,
            json=False,
        )
        cli._cmd_send(args_auto2)
        capsys.readouterr()
        _register(source, "sender-auto", "host-a", project="project-a", worktree="wt-auto")
        cli._cmd_send(args_auto2)
        retry_human = capsys.readouterr()
        assert "(no reply-to:" in retry_human.out
        assert "reply-to: live:host-a:project-a:wt-auto" not in retry_human.out

        # Transition 6 (404 proven non-admission): initial send to an unregistered target
        # fails with 404; after sender expires and target registers, retry re-evaluates
        # and omits the now-stale local reply_to instead of replaying it.
        args_404 = argparse.Namespace(
            target="live:host-b:project-a:wt-late-recipient",
            prompt="refused then retried",
            reply_to="live:host-a:project-a:wt-auto",
            idempotency_key="key-404-reeval",
            no_wait=True,
            json=True,
        )
        with pytest.raises(SystemExit) as not_found:
            cli._cmd_send(args_404)
        assert not_found.value.code == 69
        capsys.readouterr()
        source.execute_write(
            "UPDATE live_sessions SET updated_at=? WHERE session_id=?",
            (time.time() - 600, "sender-auto"),
        )
        _register(hosting, "late-recipient", "host-b", worktree="wt-late-recipient")
        cli._cmd_send(args_404)
        retried_after_404 = json.loads(capsys.readouterr().out)
        assert retried_after_404["reply_to"] is None
        assert retried_after_404["reply_to_omitted_reason"] == "local_reply_to_unregistered"
        late_msgs = hosting.list_pending_live_messages("late-recipient")
        assert len(late_msgs) == 1 and late_msgs[0]["reply_to"] is None

        # Transition 7 (successful send -> transient recipient 404 -> recipient recovery):
        # a 404 on a retry MUST NOT clear the already-accepted reply-to binding; if the
        # sender then becomes stale and retries again after recipient recovery, the retry
        # still forwards the original reply_to and gets duplicate=True (no HTTP 409).
        _register(source, "sender-auto", "host-a", project="project-a", worktree="wt-auto")
        args_transient_404 = argparse.Namespace(
            target="live:host-b:project-a:wt-late-recipient",
            prompt="accepted then recipient transiently 404",
            reply_to="live:host-a:project-a:wt-auto",
            idempotency_key="key-accepted-then-404-then-recover",
            no_wait=True,
            json=True,
        )
        cli._cmd_send(args_transient_404)
        accepted_first = json.loads(capsys.readouterr().out)
        # Recipient temporarily expires -> retry sees 404 session_not_found.
        hosting.execute_write(
            "UPDATE live_sessions SET status='expired', updated_at=? WHERE session_id=?",
            (time.time() - 600, "late-recipient"),
        )
        with pytest.raises(SystemExit) as transient_404:
            cli._cmd_send(args_transient_404)
        assert transient_404.value.code == 69
        capsys.readouterr()
        # Sender becomes stale AND recipient recovers -> retry must still return the
        # original receipt as a duplicate rather than failing with 409 idempotency_conflict.
        source.execute_write(
            "UPDATE live_sessions SET updated_at=? WHERE session_id=?",
            (time.time() - 600, "sender-auto"),
        )
        _register(hosting, "late-recipient", "host-b", worktree="wt-late-recipient")
        cli._cmd_send(args_transient_404)
        recovered_retry = json.loads(capsys.readouterr().out)
        assert recovered_retry["message_id"] == accepted_first["message_id"]
        assert recovered_retry["duplicate"] is True

        # Transition 8 (overlapping double-404 vs overlapping 404 + accepted):
        # Two overlapping same-key sends that both get 404 must release the binding
        # once both settle, so a later retry after sender expiry re-evaluates and omits
        # the stale reply_to. Conversely, if one overlapping send is accepted/uncertain,
        # the binding becomes sticky and survives the other's 404.
        from agent_bridge.live_peer_address import bind_local_reply_to, settle_reply_to_decision

        _register(source, "sender-auto", "host-a", project="project-a", worktree="wt-auto")
        now_t = time.time()
        eff_a, reason_a, tok_a = bind_local_reply_to(
            source_app.state, "live:host-a:project-a:wt-auto", now=now_t,
            host="host-b", target="live:host-b:project-a:wt-double-404",
            idempotency_key="key-overlapping-double-404",
        )
        eff_b, reason_b, tok_b = bind_local_reply_to(
            source_app.state, "live:host-a:project-a:wt-auto", now=now_t,
            host="host-b", target="live:host-b:project-a:wt-double-404",
            idempotency_key="key-overlapping-double-404",
        )
        assert eff_a == eff_b == "live:host-a:project-a:wt-auto"
        assert reason_a is None and reason_b is None
        assert tok_a and tok_a == tok_b
        # First overlapping 404 keeps the binding alive while the second is still in flight.
        settle_reply_to_decision(
            source_app.state, host="host-b", target="live:host-b:project-a:wt-double-404",
            idempotency_key="key-overlapping-double-404", origin_token=tok_a,
            admitted_or_uncertain=False,
        )
        assert source.execute_read(
            "SELECT in_flight, sticky FROM remote_reply_to_decisions WHERE idempotency_key=?",
            ("key-overlapping-double-404",),
        )[0]["in_flight"] == 1
        # Second overlapping 404 settles the last outstanding attempt -> binding deleted.
        settle_reply_to_decision(
            source_app.state, host="host-b", target="live:host-b:project-a:wt-double-404",
            idempotency_key="key-overlapping-double-404", origin_token=tok_b,
            admitted_or_uncertain=False,
        )
        assert source.execute_read(
            "SELECT 1 FROM remote_reply_to_decisions WHERE idempotency_key=?",
            ("key-overlapping-double-404",),
        ) == []
        # Sender now expires -> next retry re-evaluates fresh and omits stale reply_to.
        source.execute_write(
            "UPDATE live_sessions SET updated_at=? WHERE session_id=?",
            (time.time() - 600, "sender-auto"),
        )
        eff_c, reason_c, tok_c = bind_local_reply_to(
            source_app.state, "live:host-a:project-a:wt-auto", now=time.time(),
            host="host-b", target="live:host-b:project-a:wt-double-404",
            idempotency_key="key-overlapping-double-404",
        )
        assert eff_c is None and reason_c == "local_reply_to_unregistered" and tok_c

        # Overlapping 404 + accepted (200) keeps the binding sticky.
        _register(source, "sender-auto", "host-a", project="project-a", worktree="wt-auto")
        _, _, tok_d1 = bind_local_reply_to(
            source_app.state, "live:host-a:project-a:wt-auto", now=time.time(),
            host="host-b", target="live:host-b:project-a:wt-mixed",
            idempotency_key="key-overlapping-404-and-200",
        )
        _, _, tok_d2 = bind_local_reply_to(
            source_app.state, "live:host-a:project-a:wt-auto", now=time.time(),
            host="host-b", target="live:host-b:project-a:wt-mixed",
            idempotency_key="key-overlapping-404-and-200",
        )
        settle_reply_to_decision(
            source_app.state, host="host-b", target="live:host-b:project-a:wt-mixed",
            idempotency_key="key-overlapping-404-and-200", origin_token=tok_d1,
            admitted_or_uncertain=True,
        )
        settle_reply_to_decision(
            source_app.state, host="host-b", target="live:host-b:project-a:wt-mixed",
            idempotency_key="key-overlapping-404-and-200", origin_token=tok_d2,
            admitted_or_uncertain=False,
        )
        source.execute_write(
            "UPDATE live_sessions SET updated_at=? WHERE session_id=?",
            (time.time() - 600, "sender-auto"),
        )
        eff_d3, reason_d3, _ = bind_local_reply_to(
            source_app.state, "live:host-a:project-a:wt-auto", now=time.time(),
            host="host-b", target="live:host-b:project-a:wt-mixed",
            idempotency_key="key-overlapping-404-and-200",
        )
        assert eff_d3 == "live:host-a:project-a:wt-auto" and reason_d3 is None

        # Transition 9 (readiness refusal before binding): when Bridge is still
        # initializing (ready=False -> HTTP 503), no reply-to binding is allocated;
        # after sender expires and Bridge becomes ready, same-key retry evaluates fresh
        # and omits the stale reply_to instead of replaying an un-sent binding.
        _register(source, "sender-auto", "host-a", project="project-a", worktree="wt-auto")
        source_app.state.ready = False
        args_unready = argparse.Namespace(
            target="live:host-b:project-a:wt-late-recipient",
            prompt="sent during init",
            reply_to="live:host-a:project-a:wt-auto",
            idempotency_key="key-unready-503",
            no_wait=True,
            json=True,
        )
        with pytest.raises(BridgeClientError) as unready_err:
            cli._cmd_send(args_unready)
        assert unready_err.value.status == 503
        assert source.execute_read(
            "SELECT 1 FROM remote_reply_to_decisions WHERE idempotency_key=?",
            ("key-unready-503",),
        ) == []
        source.execute_write(
            "UPDATE live_sessions SET updated_at=? WHERE session_id=?",
            (time.time() - 600, "sender-auto"),
        )
        source_app.state.ready = True
        cli._cmd_send(args_unready)
        after_ready = json.loads(capsys.readouterr().out)
        assert after_ready["reply_to"] is None
        assert after_ready["reply_to_omitted_reason"] == "local_reply_to_unregistered"

        # Transition 10 (replacement interleaving atomicity): while attempt A evaluates
        # outside the write lock, a conflicting attempt B binds and is refused/deleted,
        # and a matching attempt C binds; when A enters the atomic write transaction, A
        # returns C's token AND atomically increments in_flight to 2 so C's 404 cannot
        # delete the binding while A is still in flight.
        import agent_bridge.live_peer_address as lpa

        _register(source, "sender-auto", "host-a", project="project-a", worktree="wt-auto")
        orig_eval = lpa._evaluate_local_reply_to
        c_token_holder: list[str] = []
        interleaved = {"done": False}

        def interleaved_eval(state: Any, reply_to_arg: str | None, *, now: float) -> tuple[str | None, str | None]:
            res = orig_eval(state, reply_to_arg, now=now)
            if not interleaved["done"]:
                interleaved["done"] = True
                # Conflicting B binds and is refused (404 -> deleted), then matching C binds.
                _, _, tok_b_conflict = bind_local_reply_to(
                    state, "live:host-a:project-a:wt-other", now=now,
                    host="host-b", target="live:host-b:project-a:wt-replace",
                    idempotency_key="key-replace-interleave",
                )
                settle_reply_to_decision(
                    state, host="host-b", target="live:host-b:project-a:wt-replace",
                    idempotency_key="key-replace-interleave", origin_token=tok_b_conflict,
                    admitted_or_uncertain=False,
                )
                _, _, tok_c_match = bind_local_reply_to(
                    state, "live:host-a:project-a:wt-auto", now=now,
                    host="host-b", target="live:host-b:project-a:wt-replace",
                    idempotency_key="key-replace-interleave",
                )
                assert tok_c_match is not None
                c_token_holder.append(tok_c_match)
            return res

        monkeypatch.setattr(lpa, "_evaluate_local_reply_to", interleaved_eval)
        eff_a_rep, reason_a_rep, tok_a_rep = bind_local_reply_to(
            source_app.state, "live:host-a:project-a:wt-auto", now=time.time(),
            host="host-b", target="live:host-b:project-a:wt-replace",
            idempotency_key="key-replace-interleave",
        )
        assert eff_a_rep == "live:host-a:project-a:wt-auto" and reason_a_rep is None
        assert len(c_token_holder) == 1 and tok_a_rep == c_token_holder[0]
        row_rep = source.execute_read(
            "SELECT in_flight, sticky FROM remote_reply_to_decisions WHERE idempotency_key=?",
            ("key-replace-interleave",),
        )[0]
        assert row_rep["in_flight"] == 2 and row_rep["sticky"] == 0
        # C gets 404 -> binding must survive with in_flight=1 while A is in flight.
        settle_reply_to_decision(
            source_app.state, host="host-b", target="live:host-b:project-a:wt-replace",
            idempotency_key="key-replace-interleave", origin_token=c_token_holder[0],
            admitted_or_uncertain=False,
        )
        row_after_c = source.execute_read(
            "SELECT in_flight, sticky FROM remote_reply_to_decisions WHERE idempotency_key=?",
            ("key-replace-interleave",),
        )
        assert len(row_after_c) == 1 and row_after_c[0]["in_flight"] == 1
        # A succeeds -> binding becomes sticky=1, in_flight=0.
        settle_reply_to_decision(
            source_app.state, host="host-b", target="live:host-b:project-a:wt-replace",
            idempotency_key="key-replace-interleave", origin_token=tok_a_rep,
            admitted_or_uncertain=True,
        )
        row_after_a = source.execute_read(
            "SELECT in_flight, sticky FROM remote_reply_to_decisions WHERE idempotency_key=?",
            ("key-replace-interleave",),
        )[0]
        assert row_after_a["in_flight"] == 0 and row_after_a["sticky"] == 1
    finally:
        source.close()
        hosting.close()


def test_remote_send_omits_unregistered_local_reply_to_and_keeps_verified_or_foreign(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    source, hosting = Database(tmp_path / "source.db"), Database(tmp_path / "hosting.db")
    try:
        _register(hosting, "recipient", "host-b", worktree="wt-b")
        source_app, source_client = _bridge(source)
        source_app.state.resolver = SimpleNamespace(_local_machine=SimpleNamespace(key="host-a"))
        _hosting_app, hosting_client = _bridge(hosting)
        _route_through_versioned_carrier(source_app, hosting_client, 5)
        monkeypatch.setattr(cli, "_get_client", lambda: source_client)
        monkeypatch.setattr(cli, "_live_sender_label", lambda _: "wt-a")

        # 1) Unregistered local reply-to is omitted before forwarding, with a warning.
        cli._cmd_send(argparse.Namespace(
            target="live:host-b:project-a:wt-b",
            prompt="hello without inbox",
            reply_to="live:host-a:project-a:wt-unregistered",
            no_wait=True,
            json=False,
        ))
        out = capsys.readouterr()
        assert "Omitted unroutable reply-to" in out.err
        assert "(no reply-to:" in out.out
        msgs = hosting.list_pending_live_messages("recipient")
        assert len(msgs) == 1 and msgs[0]["reply_to"] is None

        # 2) Registered fresh local reply-to is verified and preserved.
        _register(source, "sender-live", "host-a", project="project-a", worktree="wt-a")
        cli._cmd_send(argparse.Namespace(
            target="live:host-b:project-a:wt-b",
            prompt="hello with inbox",
            reply_to="live:host-a:project-a:wt-a",
            no_wait=True,
            json=False,
        ))
        out2 = capsys.readouterr()
        assert "reply-to: live:host-a:project-a:wt-a" in out2.out
        msgs = hosting.list_pending_live_messages("recipient")
        assert msgs[-1]["reply_to"] == "live:host-a:project-a:wt-a"

        # 3) Foreign-machine reply-to passes through untouched (not verified locally).
        cli._cmd_send(argparse.Namespace(
            target="live:host-b:project-a:wt-b",
            prompt="hello foreign reply-to",
            reply_to="live:host-c:project-a:wt-c",
            no_wait=True,
            json=False,
        ))
        msgs = hosting.list_pending_live_messages("recipient")
        assert msgs[-1]["reply_to"] == "live:host-c:project-a:wt-c"
    finally:
        source.close()
        hosting.close()


def test_address_metadata_is_not_a_session_id() -> None:
    assert str(LivePeerAddress.from_registration({
        "machine": "host-a", "repo": "project-a", "worktree_id": "wt-a", "session_id": "temporary",
    })) == "live:host-a:project-a:wt-a"


def test_registered_caller_address_does_not_require_worktrees_sibling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_worktrees_get", lambda _: None)
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "caller")
    client = SimpleNamespace(resolve_live_session=lambda _: {
        "machine": "host-a", "repo": "project-a", "worktree_id": "wt-a",
    }, daemon_supports=lambda _: True)
    monkeypatch.setattr(cli, "_get_client", lambda: client)
    assert cli._live_reply_to(argparse.Namespace()) == "live:host-a:project-a:wt-a"


def test_unrepresented_hosted_caller_keeps_legacy_bridge_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "_worktrees_get", lambda _: None)
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "conversation")
    monkeypatch.setenv("AGENT_BRIDGE_SESSION_ID", "bridge-session")
    monkeypatch.setattr(cli, "_get_client", lambda: SimpleNamespace(
        resolve_live_session=lambda _: {}, daemon_supports=lambda _: True,
    ))
    assert cli._live_reply_to(argparse.Namespace()) == "bridge-session"


@pytest.mark.parametrize("metadata", [
    {"machine": "host name", "repo": "project-a", "worktree_id": "wt-a"},
    {"machine": "host-a", "repo": "project name", "worktree_id": "wt-a"},
    {"machine": "host-a", "repo": "project-a", "worktree_id": "work tree"},
])
def test_unencodable_registration_keeps_legacy_reply_with_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], metadata: dict[str, str],
) -> None:
    monkeypatch.setattr(cli, "_worktrees_get", lambda _: None)
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "caller")
    monkeypatch.setenv("AGENT_BRIDGE_SESSION_ID", "legacy-bridge-session")
    monkeypatch.setattr(cli, "_get_client", lambda: SimpleNamespace(
        resolve_live_session=lambda _: metadata, daemon_supports=lambda _: True,
    ))
    assert LivePeerAddress.from_registration(metadata) is None
    assert cli._live_reply_to(argparse.Namespace()) == "legacy-bridge-session"
    assert "local-only" in capsys.readouterr().err


@pytest.mark.parametrize("version", [32, 34])
@pytest.mark.parametrize("worktree", [None, "wt-caller"])
def test_new_payload_old_daemon_cli_call_and_reverse_reply_use_legacy_handle(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    version: int, worktree: str | None,
) -> None:
    _register(tmp_db, "caller-session", "host-a", worktree="wt-caller")
    _register(tmp_db, "recipient", "host-a", worktree="wt-recipient")
    collision = "live:host-a:project-a:wt-caller"
    _register(tmp_db, collision, "other-host", worktree="wt-collision")
    _app, client = _bridge(tmp_db)
    cast(Any, client).daemon_supports = lambda floor: version >= floor
    monkeypatch.setattr(cli, "_get_client", lambda: client)
    monkeypatch.setattr(cli, "_live_sender_label", lambda _: "caller")
    monkeypatch.setattr(
        cli, "_worktrees_get",
        lambda key: f"C:/worktrees/{worktree}" if key == "worktree-dir" and worktree else None,
    )
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "caller-session")
    monkeypatch.setenv("AGENT_BRIDGE_SESSION_ID", "caller-session")
    cli._cmd_send(argparse.Namespace(
        target="recipient", prompt="legacy call", no_wait=True, json=True,
    ))
    envelope = tmp_db.list_pending_live_messages("recipient")[0]
    assert envelope["reply_to"] == (worktree or "caller-session")
    cli._cmd_send(argparse.Namespace(
        target=envelope["reply_to"], prompt="legacy response", no_wait=True, json=True,
        reply_to="recipient",
    ))
    assert tmp_db.list_pending_live_messages("caller-session")[0]["body"] == "legacy response"
    assert tmp_db.list_pending_live_messages(collision) == []
    assert "local-only" in capsys.readouterr().err


@pytest.mark.parametrize("version", [32, 34])
@pytest.mark.parametrize("worktree", [None, "wt-caller"])
def test_new_payload_old_daemon_keeps_legacy_automatic_reply(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    version: int, worktree: str | None,
) -> None:
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "caller-conversation")
    monkeypatch.setenv("AGENT_BRIDGE_SESSION_ID", "caller-session")
    monkeypatch.setattr(
        cli, "_worktrees_get",
        lambda key: f"C:/worktrees/{worktree}" if key == "worktree-dir" and worktree else None,
    )
    checked: list[int] = []

    def supports(floor: int) -> bool:
        checked.append(floor)
        return version >= floor

    monkeypatch.setattr(cli, "_get_client", lambda: SimpleNamespace(
        daemon_supports=supports,
        resolve_live_session=lambda _: pytest.fail("old daemon metadata must not advertise a peer"),
    ))
    assert cli._live_reply_to(argparse.Namespace()) == (worktree or "caller-session")
    assert checked == [35]
    assert "local-only" in capsys.readouterr().err


@pytest.mark.parametrize("wait_timeout,timeout", [
    (120.0, 135.0), (600.0, 615.0), (1.0, 20.0), (0.0, 20.0), (0.25, 20.0),
])
def test_waited_client_defaults_cover_operation_and_read_deadlines(
    monkeypatch: pytest.MonkeyPatch, wait_timeout: float, timeout: float,
) -> None:
    from agent_bridge.remote_timeouts import REMOTE_CARRIER_STARTUP_TIMEOUT

    captured: dict[str, Any] = {}
    client = BridgeClient("http://testserver", "fixture-token", connect_grace=0)

    def request(
        method: str, path: str, data: dict[str, Any] | None = None, *,
        request_timeout: float | None = None, allow_retry: bool = True,
        _endpoint: str | None = None,
    ) -> dict[str, Any]:
        if path == "/health":
            assert _endpoint in (None, client._base)
            return {"protocol_version": HTTP_PROTOCOL_VERSION,
                    "min_protocol_version": HTTP_PROTOCOL_MIN_SUPPORTED}
        assert _endpoint == client._base
        captured.update(data=data, read_timeout=request_timeout)
        assert allow_retry is False
        return {"message_id": 1}

    monkeypatch.setattr(client, "_request", request)
    client.send_remote_live_message(
        "host-b", "live:host-b:project-a:wt-b", sender="peer",
        message="call", wait=True, wait_timeout=wait_timeout,
    )
    assert captured["data"]["timeout"] == timeout
    assert captured["read_timeout"] == REMOTE_CARRIER_STARTUP_TIMEOUT + timeout + 15.0


@pytest.mark.parametrize("wait_timeout,timeout", [
    (None, 135.0), (600.0, 615.0), (1.0, 20.0), (0.0, 20.0), (0.25, 20.0),
])
def test_waited_http_defaults_cover_carrier_deadline(
    tmp_path: Path, wait_timeout: float | None, timeout: float,
) -> None:
    db = Database(tmp_path / "http.db")
    try:
        app, client = _bridge(db)
        service = RemoteOperationService(cast(Any, SimpleNamespace()))
        app.state.remote_operations = service
        captured: dict[str, Any] = {}

        async def request(
            host: str, payload: dict[str, Any], *, timeout: float | None,
        ) -> dict[str, Any]:
            captured.update(timeout=timeout, payload=payload)
            return {"result": {"message_id": 1}}

        cast(Any, service)._request = request
        body: dict[str, Any] = {"sender": "peer", "message": "call", "wait": True}
        if wait_timeout is not None:
            body["wait_timeout"] = wait_timeout
        response = client.http.post(
            "/api/v1/remote/host-b/live-sessions/live:host-b:project-a:wt-b/messages", json=body,
        )
        assert response.status_code == 200, response.text
        assert captured["timeout"] == timeout
        assert captured["payload"]["wait_timeout"] == (
            120.0 if wait_timeout is None else wait_timeout
        )
    finally:
        db.close()
