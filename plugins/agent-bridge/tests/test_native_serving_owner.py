"""Fixture-only proof that current serving and selected native ownership differ."""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from zdd import diagnostics, process_exit

import agent_bridge
from agent_bridge import boot_enrollment, config, native_serving_owner, serving_reconcile, venue_cli
from agent_bridge.install_paths import systemd_unit_name
from agent_bridge.protocol import HTTP_PROTOCOL_VERSION
from agent_bridge.service_process_state import _service_health_on_port

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux selected native serving proof")


@dataclass
class BoundService:
    root: Path
    fields: dict[str, str]
    cgroups: set[str]
    requests: list[tuple[str, bool]]
    native_calls: list[tuple[str, ...]]
    auth: str = "required"
    health_redirect: bool = False
    server: ThreadingHTTPServer | None = None


@pytest.fixture
def bound_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[BoundService]:
    root = tmp_path / "apps" / "agent-bridge"
    root.mkdir(parents=True)
    home = tmp_path / "home"
    unit = systemd_unit_name(root)
    fragment = home / ".config/systemd/user" / unit
    fragment.parent.mkdir(parents=True)
    launcher = home / ".local/bin/agent-bridge"
    fragment.write_text(boot_enrollment.render_unit(root, launcher), encoding="utf-8")
    fragment.chmod(0o644)
    group = f"/user.slice/user-123.slice/user@123.service/app.slice/{unit}"
    pid = os.getpid()
    fixture = BoundService(
        root,
        {
            "Id": unit, "LoadState": "loaded", "UnitFileState": "enabled",
            "FragmentPath": str(fragment), "DropInPaths": "", "WorkingDirectory": str(root),
            "ActiveState": "active", "SubState": "running", "MainPID": str(pid),
            "ControlGroup": group, "InvocationID": "1" * 32, "NeedDaemonReload": "no",
        },
        {group}, [], [],
    )

    def show(*args: str) -> str:
        fixture.native_calls.append(args)
        assert args[:4] == ("systemctl", "--user", "show", "--all")
        assert args[-1] == unit
        _, _, fields = args[-2].partition("=")
        return "".join(f"{key}={fixture.fields[key]}\n" for key in fields.split(","))

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parts = self.headers.get("Authorization", "").split()
            authenticated = parts == ["Bearer", "isolated-proof-fixture"]
            fixture.requests.append((self.path, authenticated))
            if self.path == "/health" and fixture.health_redirect:
                self.send_response(302)
                self.send_header("Location", "/different-endpoint")
                self.end_headers()
            elif self.path in {"/health", "/different-endpoint"}:
                body = json.dumps(health).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif fixture.auth == "redirect":
                self.send_response(302)
                self.send_header("Location", "/different-endpoint")
                self.end_headers()
            elif fixture.auth == "denied" or (fixture.auth != "open" and not authenticated):
                self.send_response(401)
                self.end_headers()
            else:
                body = b'{"epoch":"fixture","head":0,"floor":1}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header(
                    "Content-Length", str(len(body) + (5 if fixture.auth == "truncated" else 0)),
                )
                self.end_headers()
                self.wfile.write(body)

    read_text = Path.read_text

    def read_cgroups(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == Path(f"/proc/{pid}/cgroup"):
            return "".join(f"0::{entry}\n" for entry in fixture.cgroups) + "2:cpu:/other\n"
        return read_text(path, *args, **kwargs)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        fixture.server = server
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            route = {
                "bind": "127.0.0.1", "port": server.server_port, "pid": pid,
                "generation": 7, "version": "1.2.3", "process_start_time": "123456",
            }
            (root / "auth.yaml").write_text("token: isolated-proof-fixture\n", encoding="utf-8")
            (root / "active.json").write_text(json.dumps({"active": route}), encoding="utf-8")
            health = {
                "status": "ok", "service": "agent-bridge", "ready": True, "draining": False,
                "version": "1.2.3", "protocol_version": HTTP_PROTOCOL_VERSION,
                "slot": {"pid": pid, "role": "active", "active": route},
            }
            core = Mock()
            core._service_health_on_port.side_effect = _service_health_on_port
            core._pid_is_agent_bridge.return_value = True
            core._json_out.side_effect = lambda value: print(json.dumps(value))
            reference = MagicMock(pid=pid, start_time="123456")
            reference.__enter__.return_value = reference
            reference.wait.return_value = False
            monkeypatch.setattr(serving_reconcile, "_core", lambda: core)
            monkeypatch.setattr(venue_cli, "_core", lambda: core)
            monkeypatch.setattr(diagnostics, "process_start_time", lambda _pid: "123456")
            monkeypatch.setattr(process_exit, "open_process", lambda *_args: reference)
            monkeypatch.setattr(config, "config_dir", lambda: root)
            monkeypatch.setattr(agent_bridge, "__version__", "1.2.3")
            monkeypatch.setattr(Path, "home", lambda: home)
            monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
            monkeypatch.setattr(boot_enrollment, "_selected_launcher", lambda _home: (root, launcher))
            monkeypatch.setattr(boot_enrollment, "_check_path", lambda _path: None)
            monkeypatch.setattr(boot_enrollment, "_native", show)
            monkeypatch.setattr(Path, "read_text", read_cgroups)
            monkeypatch.setenv("no_proxy", "127.0.0.1")
            yield fixture
        finally:
            server.shutdown()
            worker.join(timeout=3)
            assert not worker.is_alive()


def _probe(capsys: pytest.CaptureFixture[str], *, native: bool = True) -> tuple[int, dict[str, Any]]:
    from agent_bridge.__main__ import build_parser

    flags = ["deploy", "--reconcile-serving", "--probe-serving", "--json"]
    if native:
        flags.append("--probe-native-owner")
    args = build_parser().parse_args(flags)
    with pytest.raises(SystemExit) as result:
        venue_cli._cmd_deploy(args)
    code = result.value.code
    assert isinstance(code, int)
    return code, json.loads(capsys.readouterr().out)


def test_native_probe_verifies_current_exact_unit_and_authenticated_access(
    bound_service: BoundService, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    code, outcome = _probe(capsys)
    assert code == 0, outcome
    assert outcome["native_owner"] == {
        "state": "verified", "unit": bound_service.fields["Id"], "main_pid": os.getpid(),
    }
    assert outcome["consumer_continuity"] == "unverified"
    assert bound_service.requests == [
        ("/health", False), ("/api/v1/status", False), ("/api/v1/status", True),
    ]
    assert len(bound_service.native_calls) == 2


@pytest.mark.parametrize(
    "fields,cgroup_matches",
    [({"ActiveState": "inactive", "MainPID": "0"}, True), ({"MainPID": "0"}, True),
     ({"NeedDaemonReload": "yes"}, True), ({}, False)],
)
def test_current_worker_without_exact_native_ownership_refuses_without_effect(
    bound_service: BoundService, capsys: pytest.CaptureFixture[str],
    fields: dict[str, str], cgroup_matches: bool,
) -> None:
    bound_service.fields.update(fields)
    if not cgroup_matches:
        bound_service.cgroups = {bound_service.fields["ControlGroup"] + "/unadmitted.scope"}
    route = bound_service.root / "active.json"
    old = route.read_bytes()
    assert _probe(capsys, native=False) == (
        0, {"ok": True, "serving_reconcile": "current", "skipped": False},
    )
    code, result = _probe(capsys)
    assert code == 1 and result["ok"] is False
    assert route.read_bytes() == old
    assert bound_service.requests == [("/health", False), ("/health", False)]


@pytest.mark.parametrize("auth", ["open", "denied", "redirect", "truncated"])
def test_native_proof_rejects_unauthenticated_or_redirected_status(
    bound_service: BoundService, capsys: pytest.CaptureFixture[str], auth: str,
) -> None:
    bound_service.auth = auth
    code, result = _probe(capsys)
    assert code == 1 and result["ok"] is False
    assert "native_owner" not in result and "isolated-proof-fixture" not in str(result)
    expected = [("/health", False), ("/api/v1/status", False)]
    if auth in {"denied", "truncated"}:
        expected.append(("/api/v1/status", True))
    assert bound_service.requests == expected


def test_native_probe_does_not_follow_initial_health_redirect(
    bound_service: BoundService, capsys: pytest.CaptureFixture[str],
) -> None:
    bound_service.health_redirect = True
    code, result = _probe(capsys)
    assert code == 1 and result["ok"] is False
    assert bound_service.requests == [("/health", False)]
    assert bound_service.native_calls == []


@pytest.mark.parametrize("changed", ["invocation", "route"])
def test_native_ownership_change_during_authenticated_observation_refuses(
    bound_service: BoundService, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    changed: str,
) -> None:
    verify = native_serving_owner._verify_authenticated_access

    def changed_after_auth(*args: Any) -> None:
        verify(*args)
        if changed == "invocation":
            bound_service.fields["InvocationID"] = "2" * 32
        else:
            path = bound_service.root / "active.json"
            table = json.loads(path.read_text(encoding="utf-8"))
            table["active"]["generation"] += 1
            path.write_text(json.dumps(table), encoding="utf-8")

    monkeypatch.setattr(native_serving_owner, "_verify_authenticated_access", changed_after_auth)
    code, result = _probe(capsys)
    assert code == 1 and "changed" in result["error"]


def test_native_proof_rejects_replaced_listener_even_when_pid_is_unchanged(
    bound_service: BoundService, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    verify = native_serving_owner._verify_authenticated_access
    original = bound_service.server
    assert original is not None
    with socket.socket() as replacement:
        def rebind(*args: Any) -> None:
            verify(*args)
            original.shutdown()
            original.server_close()
            replacement.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            replacement.bind(("127.0.0.1", original.server_port))
            replacement.listen()

        monkeypatch.setattr(native_serving_owner, "_verify_authenticated_access", rebind)
        code, result = _probe(capsys)
        assert code == 1 and "listener changed" in result["error"]


def test_native_proof_ignores_nonoverlapping_address_on_the_same_port(
    bound_service: BoundService, capsys: pytest.CaptureFixture[str],
) -> None:
    assert bound_service.server is not None
    with socket.socket() as other:
        other.bind(("127.0.0.2", bound_service.server.server_port))
        other.listen()
        code, result = _probe(capsys)
    assert code == 0 and result["native_owner"]["main_pid"] == os.getpid()


@pytest.mark.skipif(not socket.has_ipv6, reason="requires an IPv6 listener")
def test_native_proof_refuses_potentially_overlapping_wildcard(
    bound_service: BoundService, capsys: pytest.CaptureFixture[str],
) -> None:
    assert bound_service.server is not None
    with socket.socket(socket.AF_INET6) as other:
        other.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        other.bind(("::", bound_service.server.server_port))
        other.listen()
        code, result = _probe(capsys)
    assert code == 1 and result["ok"] is False
    assert bound_service.requests == []


def test_native_proof_rejects_name_without_resolving_it(
    bound_service: BoundService, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = bound_service.root / "active.json"
    table = json.loads(path.read_text(encoding="utf-8"))
    table["active"]["bind"] = "unresolved.invalid"
    path.write_text(json.dumps(table), encoding="utf-8")
    resolver = Mock(side_effect=AssertionError("native proof must not resolve host names"))
    monkeypatch.setattr(socket, "getaddrinfo", resolver)
    code, result = _probe(capsys)
    assert code == 1 and result["ok"] is False
    resolver.assert_not_called()
    assert bound_service.requests == []


def test_native_owner_flag_cannot_enter_the_mutating_deploy_path() -> None:
    from agent_bridge.__main__ import build_parser

    args = build_parser().parse_args(["deploy", "--reconcile-serving", "--probe-native-owner"])
    with pytest.raises(ValueError, match="read-only"):
        venue_cli._cmd_deploy(args)
