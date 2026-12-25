import json
from argparse import Namespace
import os
import socket
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from urllib.request import urlopen

import pytest

from agent_dispatch import __main__ as cli, config, installation_policy, rendezvous
from agent_dispatch.windows_application_endpoint import OwnerUnresolved
from zdd import breadcrumb, routing

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows TCP listener ownership")


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    app = tmp_path / ".copilot-extensions" / "apps" / "agent-dispatch"
    app.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    for key in (config.RUN_DIR_ENV, config.ROUTING_DIR_ENV, config.ENDPOINT_ENV,
                "AGENT_DISPATCH_PORT", "AGENT_DISPATCH_URL", "COPILOT_EXTENSIONS_CONTEXT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(app))
    return app, tmp_path / ".agent-dispatch"


def test_split_receipts_leave_live_legacy_owner_untouched(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    app, legacy = roots
    requests: list[str] = []

    class Health(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"status": "ok", "slot": {"pid": os.getpid()}}).encode())

    with HTTPServer(("127.0.0.1", 0), Health) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            host, port = server.server_address[:2]
            assert isinstance(host, str)
            url = f"http://{host}:{port}"
            routing.publish_active(legacy, bind=host, port=port, pid=os.getpid())
            rendezvous.write_endpoint(legacy / "run", "tcp", f"{host}:{port}")
            with urlopen(url + "/health", timeout=2) as response:
                assert json.load(response)["slot"]["pid"] == os.getpid()
            (app / "active.json").write_bytes((legacy / "active.json").read_bytes())
            with pytest.raises(OwnerUnresolved, match="both installations"):
                config.client_url()
            table = routing.read_table(legacy)
            assert table is not None
            stale = {**table["active"], "pid": 99999999, "port": 1}
            (app / "active.json").write_text(json.dumps({"active": stale}), encoding="utf-8")
            rendezvous.write_endpoint(app / "run", "tcp", f"{host}:1", pid=stale["pid"])
            monkeypatch.setattr(cli, "_spawn_coordinator_process", lambda: pytest.fail("duplicate start"))
            for probe in (config.client_url, cli._lazy_start_coordinator):
                with pytest.raises(OwnerUnresolved, match="legacy coordinator"):
                    probe()
            monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", "\\\\?\\" + str(app))
            monkeypatch.setenv(config.RUN_DIR_ENV, str(app / "alternate-run"))
            with pytest.raises(OwnerUnresolved, match="legacy coordinator"):
                cli._lazy_start_coordinator()
            for args in (["print-endpoint"], ["--local", "health"], ["--local", "deploy", "--json"]):
                assert cli.main(args) != 0
                assert "legacy coordinator" in capsys.readouterr().err
            assert requests == ["/health"]
            monkeypatch.setenv(config.ROUTING_DIR_ENV, str(legacy))
            with pytest.raises(OwnerUnresolved, match="directories point into the legacy installation"):
                config.client_url()
            monkeypatch.setenv("AGENT_DISPATCH_URL", url)
            assert config.client_url() == url
        finally:
            server.shutdown()
            thread.join()


def test_selected_receipt_requires_current_listener_and_birth(roots: tuple[Path, Path]) -> None:
    app, _ = roots

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        host, port = listener.getsockname()
        routing.publish_active(app, bind=host, port=port, pid=os.getpid())
        assert config.client_url() == f"http://{host}:{port}"
        table = routing.read_table(app)
        assert table is not None
        table["active"]["process_start_time"] = "1"
        (app / "active.json").write_text(json.dumps(table), encoding="utf-8")
        with pytest.raises(OwnerUnresolved, match="another process or generation"):
            config.client_url()


def test_absent_application_route_does_not_invent_a_port(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, legacy = roots
    with pytest.raises(OwnerUnresolved, match="no live coordinator"):
        config.client_url()
    assert not config.has_live_local_coordinator()
    monkeypatch.setenv("AGENT_DISPATCH_PORT", "45678")
    assert config.client_url() == "http://127.0.0.1:45678"
    (app.parent.parent / "install-footprint").write_text("new", encoding="ascii")
    assert not installation_policy.windows_policy(legacy)["start_coordinator"]
    assert not installation_policy.windows_policy(Path("\\\\?\\" + str(legacy)))["start_coordinator"]


def test_lazy_start_waits_for_selected_listener_then_health(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = roots
    monkeypatch.setattr(installation_policy, "windows_policy", lambda *a, **kw: {"start_coordinator": True})
    monkeypatch.setattr(cli, "_spawn_coordinator_process", lambda: pytest.fail("incumbent already published"))
    health = iter([False, True])
    monkeypatch.setattr(config, "_health_responsive", lambda *a, **kw: next(health))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        routing.publish_active(app, bind="dispatch.example", port=port, pid=os.getpid())
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: addresses)
        monkeypatch.setattr(time, "sleep", lambda _: listener.listen())
        assert cli._lazy_start_coordinator(timeout=3)
        assert config.client_url() == f"http://{host}:{port}"


def test_resolved_breadcrumb_is_not_a_live_owner(roots: tuple[Path, Path]) -> None:
    app, legacy = roots
    legacy.mkdir()
    for root in (app, legacy):
        breadcrumb.write_breadcrumb(root, state="rolled_back")
        assert not config.has_live_local_coordinator()
        breadcrumb.breadcrumb_path(root).write_text("{}", encoding="utf-8")
        with pytest.raises(OwnerUnresolved):
            config.has_live_local_coordinator()
        breadcrumb.clear_breadcrumb(root)


def test_unresponsive_verified_primary_preserves_configured_failover(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_dispatch import remote_dispatch

    app, _ = roots
    monkeypatch.delenv("AGENT_DISPATCH_TASK_AUTHORITY", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "https://standby.example")
    monkeypatch.setenv("AGENT_DISPATCH_FAILOVER_MACHINE", "standby")
    monkeypatch.setattr(remote_dispatch, "is_peer_machine", lambda _: True)
    monkeypatch.setattr(config, "_health_responsive", lambda *a, **kw: False)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        host, port = listener.getsockname()
        routing.publish_active(app, bind=host, port=port, pid=os.getpid())
        assert cli._resolve_client_target(Namespace())[0] == "https://standby.example"
        assert cli._should_ssh_failover(Namespace()) == "standby"


def test_deploy_recovers_empty_predecessor_before_start(
    roots: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zdd.cutover import CutoverOrchestrator

    app, _ = roots
    breadcrumb.write_breadcrumb(app, state="started", old=None)
    with pytest.raises(OwnerUnresolved):
        config.has_live_local_coordinator()

    class ReachedStart(Exception):
        pass

    def stop_before_start(_self: object, **kwargs: object) -> None:
        raise ReachedStart

    monkeypatch.setattr(CutoverOrchestrator, "run", stop_before_start)
    with pytest.raises(ReachedStart):
        cli.main(["--local", "deploy", "--json"])
    assert (breadcrumb.read_breadcrumb(app) or {}).get("state") == "rolled_back"
