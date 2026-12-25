import io
import json
import shutil
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest

from agent_vault import (
    cli,
    command_transport,
    config,
    extensions,
    gcm,
    git_credential_cli as helper,
    rendezvous,
    serving_context,
    winpipe,
)

CANARY = "synthetic-credential-canary"
PING = {
    "ok": True,
    "serving_context": {
        "state": "verified",
        "context": "windows-interactive",
        "primary_at_start": "readable",
    },
}


@pytest.fixture(autouse=True)
def isolate_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("unexpected Vault operation")

    monkeypatch.setattr(cli, "ensure_service", forbidden)
    monkeypatch.setattr(cli, "start_service", forbidden)
    monkeypatch.setattr(cli, "send_command", forbidden)
    monkeypatch.setattr(helper, "_IS_WINDOWS", True)
    monkeypatch.setattr(serving_context, "_windows_interactive", lambda: False)
    for key in ("GIT_TERMINAL_PROMPT", "GCM_INTERACTIVE", "VAULT_NONINTERACTIVE",
                gcm.RECURSION_GUARD_ENV, gcm.GCM_TIMEOUT_ENV, "CE_UPDATE_AUTH_HELPER_TIMEOUT_MS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CE_UPDATE_AUTH_DIAGNOSTICS", "1")
    monkeypatch.setattr(
        sys, "stdin",
        io.StringIO("protocol=https\nhost=example.test\npath=team/project\nusername=user\n\nignored"),
    )


def _run(
    capsys: pytest.CaptureFixture[str], *, owner: str = "reachable",
    cache: str = "readable", reason: str,
) -> None:
    assert cli.cmd_git_credential(SimpleNamespace(op="get")) == 0
    result = capsys.readouterr()
    assert not result.out
    prefix, data = result.err.rstrip("\n").split(": ", 1)
    assert prefix == "ce-update-auth-vault"
    assert CANARY not in result.err and result.err.count("\n") == 1
    assert json.loads(data) == {"owner_reachability": owner, "protected_cache": cache, "reason": reason}


@pytest.mark.parametrize("flag,value", [
    (None, None), ("GIT_TERMINAL_PROMPT", "0"), ("GCM_INTERACTIVE", "never"),
    ("VAULT_NONINTERACTIVE", ""),
])
def test_interactive_launch_fallback_respects_prompt_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    flag: str | None, value: str | None,
) -> None:
    started: list[bool] = []
    requests: list[dict[str, Any]] = []

    def ensure_service(*, quiet: bool) -> bool:
        assert quiet
        started.append(True)
        return True

    def send(request: dict[str, Any], **kwargs: Any) -> dict[str, Any] | None:
        requests.append(request)
        assert kwargs["strict_endpoint"] and kwargs["require_endpoint"]
        assert 0 < kwargs["timeout"] <= 120
        if request["action"] == "ping":
            return PING if started else None
        return {"ok": True, "username": "user", "password": CANARY}

    monkeypatch.setattr(serving_context, "_windows_interactive", lambda: True)
    monkeypatch.setattr(cli, "ensure_service", ensure_service)
    monkeypatch.setattr(cli, "send_command", send)
    if flag is not None:
        assert value is not None
        monkeypatch.setenv(flag, value)
    assert cli.cmd_git_credential(SimpleNamespace(op="get")) == 0
    assert [r["action"] for r in requests] == ["ping", "ping", "git-credential"]
    assert len(started) == 1 and requests[-1]["allow_prompt"] is (flag is None)
    out, err = capsys.readouterr()
    assert out == f"protocol=https\nhost=example.test\nusername=user\npassword={CANARY}\n"
    assert not err


@pytest.mark.parametrize("inspection_fails", [False, True])
def test_scheduled_caller_uses_existing_owner_without_prompt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], inspection_fails: bool,
) -> None:
    routes: list[object] = []
    if inspection_fails:
        def cannot_inspect() -> NoReturn:
            raise OSError(CANARY)
        monkeypatch.setattr(serving_context, "_windows_interactive", cannot_inspect)

    def send(request: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        assert kwargs["strict_endpoint"] and kwargs["require_endpoint"]
        routes.append(kwargs["_route"])
        if request["action"] == "ping":
            return PING
        assert request == {
            "action": "git-credential", "protocol": "https", "host": "example.test",
            "path": "team/project", "username": "user", "allow_prompt": False,
        }
        assert 0 < kwargs["timeout"] < 2
        return {"ok": True, "username": "user", "password": CANARY}

    monkeypatch.setattr(cli, "send_command", send)
    monkeypatch.setenv("CE_UPDATE_AUTH_HELPER_TIMEOUT_MS", "2000")
    assert cli.cmd_git_credential(SimpleNamespace(op="get")) == 0
    assert len(routes) == 2 and routes[0] is routes[1]
    assert capsys.readouterr() == (
        f"protocol=https\nhost=example.test\nusername=user\npassword={CANARY}\n", "",
    )


@pytest.mark.parametrize("pipe_error,owner,reason", [
    (2, "unreachable", "owner_unreachable"),
    (5, "access_denied", "owner_unreachable"),
    (121, "timeout", "helper_timeout"),
    (231, "timeout", "helper_timeout"),
])
def test_s4u_dial_classifies_native_pipe_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    pipe_error: int, owner: str, reason: str,
) -> None:
    class Kernel:
        def CreateFileW(self, *args: object) -> int | None:
            return winpipe._INVALID_HANDLE_VALUE

        def GetLastError(self) -> int:
            return pipe_error

        def WaitNamedPipeW(self, *args: object) -> bool:
            return False

    monkeypatch.setattr(winpipe, "IS_WINDOWS", True)
    monkeypatch.setattr(winpipe, "_kernel32", Kernel)
    monkeypatch.setattr(
        cli, "send_command", lambda request, timeout, **_: winpipe.pipe_send("synthetic", request, timeout),
    )
    _run(capsys, owner=owner, cache="unknown", reason=reason)


@pytest.mark.parametrize("reply,owner", [
    ({"ok": True, "accepting_work": False}, "not_accepting_work"),
    ({"ok": False, "code": "context_mismatch", "error": CANARY}, "session_refused"),
])
@pytest.mark.parametrize("diagnostics", ["1", "0", None])
def test_s4u_owner_refusal_never_activates_and_diagnostics_are_opt_in(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    reply: dict[str, Any], owner: str, diagnostics: str | None,
) -> None:
    def send(request: dict[str, Any], **_: object) -> dict[str, Any]:
        assert request == {"action": "ping"}
        return reply

    monkeypatch.setattr(cli, "send_command", send)
    monkeypatch.setenv("CE_UPDATE_AUTH_HELPER_TIMEOUT_MS", "40")
    if diagnostics is None:
        monkeypatch.delenv("CE_UPDATE_AUTH_DIAGNOSTICS")
    else:
        monkeypatch.setenv("CE_UPDATE_AUTH_DIAGNOSTICS", diagnostics)
    if diagnostics == "1":
        _run(capsys, owner=owner, cache="unknown", reason="owner_unreachable")
    else:
        assert cli.cmd_git_credential(SimpleNamespace(op="get")) == 0
        assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("cache,response,reason", [
    ("readable", {"ok": False, "error": CANARY}, "helper_empty"),
    ("empty", {"ok": True, "username": CANARY}, "helper_empty"),
    ("disabled", {"ok": False, "code": "host_not_allowed", "error": CANARY}, "host_not_allowed"),
    ("readable", {"ok": False, "code": "helper_timeout", "error": CANARY}, "helper_timeout"),
])
def test_s4u_lookup_reasons_do_not_expose_responses(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    cache: str, response: dict[str, Any], reason: str,
) -> None:
    def send(request: dict[str, Any], **_: object) -> dict[str, Any]:
        if request["action"] == "ping":
            return {
                "ok": True,
                "serving_context": {
                    "state": "verified",
                    "context": "windows-interactive",
                    "primary_at_start": cache,
                },
            }
        return response

    monkeypatch.setattr(cli, "send_command", send)
    _run(capsys, cache=cache, reason=reason)


@pytest.mark.parametrize("ping_reply,cache,reason", [
    ({"ok": True}, "unknown", "owner_unreachable"),
    ({"ok": True, "serving_context": {"state": "unverified", "context": "windows-interactive",
                                      "primary_at_start": "readable"}}, "readable", "owner_unreachable"),
    ({"ok": True, "serving_context": {"state": "verified", "context": "unix-user",
                                      "primary_at_start": "readable"}}, "readable", "owner_unreachable"),
    ({"ok": True, "serving_context": {"state": "verified", "context": "windows-interactive",
                                      "primary_at_start": "unreadable"}}, "unreadable", "protected_cache_unavailable"),
    ({"ok": True, "serving_context": {"state": "verified", "context": "windows-interactive",
                                      "primary_at_start": "policy_unavailable"}},
     "policy_unavailable", "protected_cache_unavailable"),
    ({"ok": True, "serving_context": {"state": "verified", "context": "windows-interactive",
                                      "primary_at_start": "unverified"}}, "unverified", "protected_cache_unavailable"),
    ({"ok": True, "serving_context": {"state": "verified", "context": "windows-interactive",
                                      "primary_at_start": CANARY}}, "unknown", "owner_unreachable"),
])
def test_unverified_windows_owner_is_refused_before_credential_lookup(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    ping_reply: dict[str, Any], cache: str, reason: str,
) -> None:
    actions: list[str] = []

    def send(request: dict[str, Any], **_: object) -> dict[str, Any]:
        actions.append(str(request["action"]))
        assert request["action"] == "ping"
        return ping_reply

    monkeypatch.setattr(cli, "send_command", send)
    _run(capsys, owner="session_refused", cache=cache, reason=reason)
    assert actions == ["ping"]


def test_ping_that_never_replies_hits_the_caller_deadline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    blocked = Event()
    monkeypatch.setattr(cli, "send_command", lambda *_, **_kw: blocked.wait(2))
    monkeypatch.setenv("CE_UPDATE_AUTH_HELPER_TIMEOUT_MS", "60")
    try:
        _run(capsys, owner="timeout", cache="unknown", reason="helper_timeout")
    finally:
        blocked.set()


def test_s4u_retries_a_transitioning_owner_with_fresh_route_and_retains_successor(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    endpoints = iter([
        rendezvous.Endpoint(transport="pipe", address="pipe-predecessor"),
        rendezvous.Endpoint(transport="pipe", address="pipe-successor"),
    ])
    discovered: list[str] = []
    calls: list[tuple[str, str]] = []

    def discover(_context: Any, *, strict: bool = False, native_local_only: bool = False) -> rendezvous.Endpoint:
        assert strict and not native_local_only
        endpoint = next(endpoints)
        discovered.append(endpoint.address)
        return endpoint

    def pipe_send(address: str, request: dict[str, Any], timeout: float | None) -> dict[str, Any]:
        calls.append((address, str(request["action"])))
        if address == "pipe-predecessor":
            return {**PING, "accepting_work": False}
        if request["action"] == "ping":
            return PING
        return {"ok": True, "username": "user", "password": CANARY}

    def unused(*args: object, **kwargs: object) -> NoReturn:
        pytest.fail("unexpected transport")

    boundary = command_transport.TransportBoundary(
        resolve_context=lambda: config.ResolvedVault(
            vault_name="default", kpdb=None, group="default", port=0, sources={},
        ),
        discover=discover,
        socket_send=unused,
        tcp_send=unused,
        pipe_send=pipe_send,
        registry=lambda: extensions.ExtensionRegistry(),
        transport_context=extensions.TransportContext,
        is_windows=True,
        is_wsl=False,
        host="127.0.0.1",
        unavailable=rendezvous.EndpointUnavailable,
        invalid=rendezvous.EndpointStateError,
    )

    def send(request: dict[str, Any], timeout: float | None = 5.0, **kwargs: Any) -> dict[str, Any] | None:
        return command_transport.send_command(boundary, request, timeout, **kwargs)

    monkeypatch.setattr(cli, "send_command", send)
    assert cli.cmd_git_credential(SimpleNamespace(op="get")) == 0
    assert discovered == ["pipe-predecessor", "pipe-successor"]
    assert calls == [
        ("pipe-predecessor", "ping"),
        ("pipe-successor", "ping"),
        ("pipe-successor", "git-credential"),
    ]
    out, err = capsys.readouterr()
    assert out == f"protocol=https\nhost=example.test\nusername=user\npassword={CANARY}\n"
    assert not err


def test_gcm_action_distinguishes_child_timeout_from_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    def expire(*args: object, **kwargs: object) -> NoReturn:
        raise subprocess.TimeoutExpired(CANARY, 1, stderr=CANARY)

    monkeypatch.setattr(gcm, "_get_gcm_path", lambda: "synthetic-gcm")
    monkeypatch.setattr(shutil, "which", lambda _: None)
    monkeypatch.setattr(subprocess, "run", expire)
    monkeypatch.setenv(gcm.GCM_HOSTS_ENV, "example.test")
    response = gcm.git_credential_action({"host": "example.test", "allow_prompt": False})
    assert response["code"] == "helper_timeout"
    assert CANARY not in json.dumps(response)
