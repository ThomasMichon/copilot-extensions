"""Tests for native config-driven upstream unlock broker support."""

from __future__ import annotations

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent_vault import config as vault_config
from agent_vault import invocation, rendezvous, unlock_broker
from agent_vault.service import VaultService


class _BrokerCaptureServer:
    def __init__(self, handler_cls: type[BaseHTTPRequestHandler]) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> _BrokerCaptureServer:
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @property
    def base_url(self) -> str:
        host, port = self.server.server_address[:2]
        host_str = host.decode("ascii") if isinstance(host, bytes) else host
        return f"http://{host_str}:{port}"


def test_validate_unlock_broker_config_rules(tmp_path: Path) -> None:
    token_file = tmp_path / "broker.env"
    token_file.write_text("BROKER_TOKEN=tok-123\n", encoding="utf-8")

    valid = unlock_broker.validate_unlock_broker_config({
        "url": "https://broker.example.test:8443/vault-broker/",
        "rendezvous_app": "vault-broker",
        "local_fallback_url": "http://127.0.0.1:20010/",
        "token_file": str(token_file),
        "token_env_key": "BROKER_TOKEN",
        "timeout_seconds": 5,
    })
    assert valid.url == "https://broker.example.test:8443/vault-broker"
    assert valid.local_fallback_url == "http://127.0.0.1:20010"
    assert valid.rendezvous_app == "vault-broker"
    assert valid.token_file == token_file
    assert valid.token_env_key == "BROKER_TOKEN"
    assert valid.timeout_seconds == 5.0

    # Remote non-HTTPS rejected
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="requires https"):
        unlock_broker.validate_unlock_broker_config({"url": "http://broker.example.test/vault"})

    # Embedded credentials / query / fragment rejected
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="credentials"):
        unlock_broker.validate_unlock_broker_config({"url": "https://user:pw@broker.example.test"})
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="query"):
        unlock_broker.validate_unlock_broker_config({"url": "https://broker.example.test?x=1"})

    # Non-loopback local_fallback_url rejected
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="loopback"):
        unlock_broker.validate_unlock_broker_config(
            {"local_fallback_url": "https://broker.example.test"},
        )

    # Relative token_file or token_env_key without token_file rejected
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="absolute path"):
        unlock_broker.validate_unlock_broker_config(
            {"url": "https://broker.example.test", "token_file": "rel.env"},
        )
    with pytest.raises(
        unlock_broker.UnlockBrokerConfigError,
        match=r"requires unlock_broker\.token_file",
    ):
        unlock_broker.validate_unlock_broker_config(
            {"url": "https://broker.example.test", "token_env_key": "TOK"},
        )

    # Unknown key and empty config rejected
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="unsupported"):
        unlock_broker.validate_unlock_broker_config(
            {"url": "https://broker.example.test", "extra": 1},
        )
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="requires at least one"):
        unlock_broker.validate_unlock_broker_config({})

    # Path traversal and bad timeout rejected
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="URL path"):
        unlock_broker.validate_unlock_broker_config(
            {"url": "https://broker.example.test", "endpoint_path": "/../secret"},
        )
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="timeout_seconds"):
        unlock_broker.validate_unlock_broker_config(
            {"url": "https://broker.example.test", "timeout_seconds": True},
        )
    with pytest.raises(unlock_broker.UnlockBrokerConfigError, match="timeout_seconds"):
        unlock_broker.validate_unlock_broker_config(
            {"url": "https://broker.example.test", "timeout_seconds": 999},
        )


def test_unlock_broker_rejected_in_repo_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_cfg = tmp_path / "global.json"
    native_cfg.write_text(json.dumps({"kpdb": str(tmp_path / "db.kdbx")}), encoding="utf-8")
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native_cfg))

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".agent-vault.json").write_text(
        json.dumps({
            "enabled": True,
            "unlock_broker": {"url": "https://evil.example.test"},
        }),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="only allowed in native global vault configuration"):
        vault_config.resolve_context(str(repo), strict=True)


def test_read_broker_token_env_and_raw_and_symlink_refusal(tmp_path: Path) -> None:
    env_file = tmp_path / "broker.env"
    env_file.write_text("# comment\nOTHER=1\nGATEWAY_TOKEN=secret-abc-99\n", encoding="utf-8")
    assert unlock_broker.read_broker_token(env_file, env_key="GATEWAY_TOKEN") == "secret-abc-99"
    assert unlock_broker.read_broker_token(env_file, env_key="MISSING") is None

    # Duplicate env key refused
    dup_file = tmp_path / "dup.env"
    dup_file.write_text("GATEWAY_TOKEN=a\nGATEWAY_TOKEN=b\n", encoding="utf-8")
    assert unlock_broker.read_broker_token(dup_file, env_key="GATEWAY_TOKEN") is None

    # Raw single-line token file
    raw_file = tmp_path / "token.txt"
    raw_file.write_text("raw-tok-42\n", encoding="utf-8")
    assert unlock_broker.read_broker_token(raw_file) == "raw-tok-42"

    # Symlink refused
    link = tmp_path / "link.env"
    try:
        link.symlink_to(env_file)
    except OSError:
        pytest.skip("symlinks unavailable")
    assert unlock_broker.read_broker_token(link, env_key="GATEWAY_TOKEN") is None


def test_fetch_broker_password_sends_exact_auth_header_and_refuses_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            captured.append((self.path, self.headers.get("Authorization")))
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/api/master-password/value")
                self.end_headers()
                return
            body = json.dumps({"password": "synthetic-broker-pass"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    token_file = tmp_path / "broker.env"
    token_file.write_text("API_TOKEN=tok-value-789\n", encoding="utf-8")
    # Ensure ambient proxy settings are ignored.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    with _BrokerCaptureServer(Handler) as srv:
        cfg = unlock_broker.validate_unlock_broker_config({
            "url": srv.base_url,
            "token_file": str(token_file),
            "token_env_key": "API_TOKEN",
        })
        assert unlock_broker.fetch_broker_password(cfg) == "synthetic-broker-pass"
        assert len(captured) == 1
        req_path, auth_header = captured[0]
        assert req_path == "/api/master-password/value"
        # Regression guard: verify the exact constructed Authorization header value
        # (protects against upstream scheme-plus-secret masking corruption).
        expected_prefix = "Bear" + "er "
        assert auth_header == expected_prefix + "tok-value-789"
        assert "*" not in auth_header

        # Redirect must be refused (never followed)
        redir_cfg = unlock_broker.validate_unlock_broker_config({
            "url": srv.base_url,
            "local_endpoint_path": "/redirect",
        })
        assert unlock_broker.fetch_broker_password(redir_cfg) is None


def test_vault_service_ensure_unlocked_uses_configured_unlock_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    kpdb = tmp_path / "test.kdbx"
    kpdb.write_bytes(b"placeholder-kdbx")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/api/master-password/value":
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps({"password": "master-from-broker"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    monkeypatch.delenv(unlock_broker.DISABLE_ENV, raising=False)
    with _BrokerCaptureServer(Handler) as srv:
        native_cfg = tmp_path / "config.json"
        native_cfg.write_text(
            json.dumps({
                "kpdb": str(kpdb),
                "unlock_broker": {
                    "url": srv.base_url,
                    "timeout_seconds": 2,
                },
            }),
            encoding="utf-8",
        )
        monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native_cfg))

        svc = VaultService()
        svc.cli = MagicMock()
        svc.cli.has_password.return_value = False
        svc.cli.verify_password.side_effect = lambda _db, pw: pw == "master-from-broker"

        # Unlocked cleanly via native config broker even with allow_prompt=False
        assert svc.ensure_unlocked(str(kpdb), reason="test-broker", allow_prompt=False) is True
        svc.cli.set_password.assert_called_once_with(str(kpdb), "master-from-broker")


def test_invocation_contract_advertises_native_unlock_broker_capability() -> None:
    caps = invocation.invocation_contract()["capabilities"]
    assert "native-unlock-broker-v1" in caps
    assert caps[-1] == "native-default-owner-v1"


def test_rendezvous_rejects_non_loopback_and_falls_back_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_paths: list[str] = []

    class FallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_paths.append(self.path)
            if self.path == "/primary/api/master-password/value":
                body = json.dumps({"password": "wrong-password"}).encode("utf-8")
            elif self.path == "/fallback/api/master-password/value":
                body = json.dumps({"password": "right-password"}).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    # Non-loopback rendezvous target must be rejected before url / local_fallback_url.
    monkeypatch.setattr(
        rendezvous,
        "read_endpoint",
        lambda *_a, **_kw: rendezvous.Endpoint(
            transport="tcp", address="192.0.2.10:20010", source="file",
        ),
    )
    monkeypatch.delenv(unlock_broker.DISABLE_ENV, raising=False)

    with _BrokerCaptureServer(FallbackHandler) as srv:
        native_cfg = tmp_path / "config.json"
        native_cfg.write_text(
            json.dumps({
                "unlock_broker": {
                    "rendezvous_app": "vault-broker",
                    "url": f"{srv.base_url}/primary",
                    "local_fallback_url": f"{srv.base_url}/fallback",
                    "timeout_seconds": 3,
                },
            }),
            encoding="utf-8",
        )
        monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native_cfg))

        result = unlock_broker.provide_configured_broker_unlock(
            lambda pw: pw == "right-password",
        )
        assert result == ("right-password", unlock_broker.PROVIDER_NAME)
        assert seen_paths == [
            "/primary/api/master-password/value",
            "/fallback/api/master-password/value",
        ]


def test_fetch_enforces_overall_monotonic_deadline_on_trickle() -> None:
    class TrickleHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "100")
            self.end_headers()
            for _ in range(10):
                try:
                    self.wfile.write(b" " * 10)
                    self.wfile.flush()
                    time.sleep(0.15)
                except OSError:
                    break

        def log_message(self, fmt: str, *args: object) -> None:
            return

    with _BrokerCaptureServer(TrickleHandler) as srv:
        cfg = unlock_broker.validate_unlock_broker_config({
            "url": srv.base_url,
            "timeout_seconds": 0.5,
        })
        start = time.monotonic()
        assert unlock_broker.fetch_broker_password(cfg) is None
        assert time.monotonic() - start < 1.2


def test_malformed_http_response_is_isolated_in_ensure_unlocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    kpdb = tmp_path / "test.kdbx"
    kpdb.write_bytes(b"placeholder-kdbx")

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(2)
    port = sock.getsockname()[1]

    def _serve_garbage() -> None:
        try:
            conn, _ = sock.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(b"NOT-HTTP-STATUS-LINE\r\n\r\n")
        except OSError:
            pass
        finally:
            sock.close()

    thread = threading.Thread(target=_serve_garbage, daemon=True)
    thread.start()

    monkeypatch.delenv(unlock_broker.DISABLE_ENV, raising=False)
    native_cfg = tmp_path / "config.json"
    native_cfg.write_text(
        json.dumps({
            "kpdb": str(kpdb),
            "unlock_broker": {
                "url": f"http://127.0.0.1:{port}",
                "timeout_seconds": 2,
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native_cfg))

    svc = VaultService()
    svc.cli = MagicMock()
    svc.cli.has_password.return_value = False
    assert svc.ensure_unlocked(str(kpdb), reason="malformed-http", allow_prompt=False) is False
    thread.join(timeout=3)


def test_runtime_enabled_and_cache_targets_accept_native_unlock_broker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_vault import cache_targets, configuration

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".agent-vault.json").write_text(json.dumps({"enabled": True}), encoding="utf-8")
    native_cfg = tmp_path / "global.json"
    native_cfg.write_text(
        json.dumps({
            "kpdb": str(tmp_path / "db.kdbx"),
            "unlock_broker": {
                "url": "https://broker.example.test/vault-broker",
                "timeout_seconds": 2,
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native_cfg))
    assert configuration.runtime_enabled(str(repo)) is True
    assert isinstance(cache_targets.configured(str(repo)), dict)


def test_rendezvous_pipe_record_uses_advertised_loopback_tcp_alt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"password": "from-alt-tcp"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    with _BrokerCaptureServer(Handler) as srv:
        host_port = srv.base_url.removeprefix("http://")
        ep = rendezvous.Endpoint(
            transport="pipe",
            address=r"\\.\pipe\vault-broker",
            source="file",
            alt=(rendezvous.Endpoint(transport="tcp", address=host_port, source="file"),),
        )
        monkeypatch.setattr(rendezvous, "read_endpoint", lambda *_a, **_kw: ep)
        cfg = unlock_broker.validate_unlock_broker_config({"rendezvous_app": "vault-broker"})
        assert unlock_broker.fetch_broker_password(cfg) == "from-alt-tcp"


def test_slow_response_headers_abort_within_deadline() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(2)
    port = sock.getsockname()[1]

    def _serve_slow_headers() -> None:
        try:
            conn, _ = sock.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(b"HTTP/1.1 200 OK\r\n")
                for i in range(15):
                    time.sleep(0.12)
                    conn.sendall(f"X-Slow-{i}: 1\r\n".encode("ascii"))
        except OSError:
            pass
        finally:
            sock.close()

    thread = threading.Thread(target=_serve_slow_headers, daemon=True)
    thread.start()

    cfg = unlock_broker.validate_unlock_broker_config({
        "url": f"http://127.0.0.1:{port}",
        "timeout_seconds": 0.5,
    })
    start = time.monotonic()
    assert unlock_broker.fetch_broker_password(cfg) is None
    assert time.monotonic() - start < 1.2
    thread.join(timeout=3)


def test_hanging_primary_reserves_budget_for_local_fallback() -> None:
    # Silent primary that accepts TCP and never replies.
    hang_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    hang_sock.bind(("127.0.0.1", 0))
    hang_sock.listen(2)
    hang_port = hang_sock.getsockname()[1]
    stop_hang = threading.Event()

    def _serve_hang() -> None:
        try:
            hang_sock.settimeout(2.0)
            conn, _ = hang_sock.accept()
            with conn:
                stop_hang.wait(timeout=3.0)
        except OSError:
            pass
        finally:
            hang_sock.close()

    hang_thread = threading.Thread(target=_serve_hang, daemon=True)
    hang_thread.start()

    class HealthyFallback(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"password": "saved-by-fallback"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    try:
        with _BrokerCaptureServer(HealthyFallback) as fallback:
            cfg = unlock_broker.validate_unlock_broker_config({
                "url": f"http://127.0.0.1:{hang_port}",
                "local_fallback_url": fallback.base_url,
                "timeout_seconds": 1.2,
            })
            start = time.monotonic()
            assert unlock_broker.fetch_broker_password(cfg) == "saved-by-fallback"
            assert time.monotonic() - start < 1.5
    finally:
        stop_hang.set()
        hang_thread.join(timeout=3)


def test_malformed_status_line_never_logs_secret_bytes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    synthetic_secret = "SYNTHETIC_SECRET_DO_NOT_LOG_987654"
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(2)
    port = sock.getsockname()[1]

    def _serve_secret_status() -> None:
        try:
            conn, _ = sock.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(f'{{"password":"{synthetic_secret}"}}\r\n\r\n'.encode())
        except OSError:
            pass
        finally:
            sock.close()

    thread = threading.Thread(target=_serve_secret_status, daemon=True)
    thread.start()

    with caplog.at_level(logging.DEBUG, logger="agent-vault.unlock-broker"):
        cfg = unlock_broker.validate_unlock_broker_config({
            "url": f"http://127.0.0.1:{port}",
            "timeout_seconds": 2,
        })
        assert unlock_broker.fetch_broker_password(cfg) is None
    assert synthetic_secret not in caplog.text
    assert "BadStatusLine" in caplog.text
    thread.join(timeout=3)


def test_stalled_dns_resolution_is_bounded_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_getaddrinfo = socket.getaddrinfo
    release_dns = threading.Event()

    def _slow_dns(host: object, *args: object, **kwargs: object) -> object:
        if host == "slow-dns.example.test":
            release_dns.wait(timeout=4.0)
            raise socket.gaierror("simulated slow dns")
        return real_getaddrinfo(host, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", _slow_dns)

    class HealthyFallback(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"password": "after-slow-dns"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    token_file = Path(__file__).resolve()
    try:
        with _BrokerCaptureServer(HealthyFallback) as fallback:
            cfg = unlock_broker.validate_unlock_broker_config({
                "url": "https://slow-dns.example.test/vault-broker",
                "token_file": str(token_file),
                "local_fallback_url": fallback.base_url,
                "timeout_seconds": 1.2,
            })
            # Bypass token parsing by returning a synthetic token for the remote URL.
            monkeypatch.setattr(unlock_broker, "read_broker_token", lambda *_a, **_kw: "tok-1")
            start = time.monotonic()
            assert unlock_broker.fetch_broker_password(cfg) == "after-slow-dns"
            assert time.monotonic() - start < 1.5
    finally:
        release_dns.set()


def test_chunked_connection_close_trickle_aborts_within_deadline() -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(2)
    port = sock.getsockname()[1]

    def _serve_chunked_trickle() -> None:
        try:
            conn, _ = sock.accept()
            with conn:
                conn.recv(1024)
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Transfer-Encoding: chunked\r\n"
                    b"Connection: close\r\n\r\n"
                    b"1\r\n{\r\n",
                )
                for _ in range(15):
                    time.sleep(0.12)
                    conn.sendall(b"1\r\n \r\n")
        except OSError:
            pass
        finally:
            sock.close()

    thread = threading.Thread(target=_serve_chunked_trickle, daemon=True)
    thread.start()

    cfg = unlock_broker.validate_unlock_broker_config({
        "url": f"http://127.0.0.1:{port}",
        "timeout_seconds": 0.5,
    })
    start = time.monotonic()
    assert unlock_broker.fetch_broker_password(cfg) is None
    assert time.monotonic() - start < 1.2
    thread.join(timeout=3)


def test_malformed_rendezvous_address_skips_to_configured_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"password": "after-bad-rv"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    bad_ep = rendezvous.Endpoint(transport="tcp", address="[::1", source="file")
    monkeypatch.setattr(rendezvous, "read_endpoint", lambda *_a, **_kw: bad_ep)
    with _BrokerCaptureServer(Handler) as srv:
        cfg = unlock_broker.validate_unlock_broker_config({
            "rendezvous_app": "vault-broker",
            "url": srv.base_url,
            "timeout_seconds": 2,
        })
        assert unlock_broker.fetch_broker_password(cfg) == "after-bad-rv"


def test_repeated_dns_timeouts_bound_workers_and_reach_third_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_getaddrinfo = socket.getaddrinfo
    release_dns = threading.Event()
    started_dns = 0
    dns_lock = threading.Lock()

    def _stalled_dns(host: object, *args: object, **kwargs: object) -> object:
        nonlocal started_dns
        if host in {"hang-1.example.test", "hang-2.example.test"}:
            with dns_lock:
                started_dns += 1
            release_dns.wait(timeout=5.0)
            raise socket.gaierror("stalled")
        return real_getaddrinfo(host, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", _stalled_dns)
    monkeypatch.setattr(unlock_broker, "read_broker_token", lambda *_a, **_kw: "tok-1")
    monkeypatch.setattr(
        unlock_broker,
        "_WORKER_SEMAPHORE",
        threading.BoundedSemaphore(2),
    )

    class HealthyFallback(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps({"password": "loopback-survived"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    token_file = Path(__file__).resolve()
    try:
        with _BrokerCaptureServer(HealthyFallback) as fallback:
            fallback_port = fallback.base_url.rsplit(":", 1)[1]
            cfg = unlock_broker.validate_unlock_broker_config({
                "url": "https://hang-1.example.test/vault-broker",
                "token_file": str(token_file),
                "local_fallback_url": f"http://localhost:{fallback_port}",
                "timeout_seconds": 0.5,
            })
            for _ in range(5):
                assert unlock_broker.fetch_broker_password(cfg) == "loopback-survived"
            assert started_dns <= 2
    finally:
        release_dns.set()


def test_stalled_tls_handshake_aborts_within_deadline() -> None:
    # TCP listener that accepts immediately and never speaks TLS.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(2)
    port = sock.getsockname()[1]
    stop = threading.Event()

    def _serve_stalled_tls() -> None:
        try:
            sock.settimeout(2.0)
            conn, _ = sock.accept()
            with conn:
                stop.wait(timeout=3.0)
        except OSError:
            pass
        finally:
            sock.close()

    thread = threading.Thread(target=_serve_stalled_tls, daemon=True)
    thread.start()
    try:
        cfg = unlock_broker.validate_unlock_broker_config({
            "url": f"https://127.0.0.1:{port}",
            "timeout_seconds": 0.5,
        })
        start = time.monotonic()
        assert unlock_broker.fetch_broker_password(cfg) is None
        assert time.monotonic() - start < 1.2
    finally:
        stop.set()
        thread.join(timeout=3)


def test_read_broker_token_refuses_replacement_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    token_file = tmp_path / "broker.env"
    token_file.write_text("TOKEN=original\n", encoding="utf-8")
    replacement = tmp_path / "other.env"
    replacement.write_text("TOKEN=swapped\n", encoding="utf-8")

    real_open = os.open
    real_close = os.close
    opened_fds: list[int] = []
    closed_fds: list[int] = []

    def _racy_open(path: object, flags: int, *args: object, **kwargs: object) -> int:
        if Path(str(path)) == token_file:
            # Simulate atomic replacement between lstat() and open().
            fd = real_open(replacement, flags, *args, **kwargs)  # type: ignore[arg-type]
            opened_fds.append(fd)
            return fd
        return real_open(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    def _track_close(fd: int) -> None:
        closed_fds.append(fd)
        real_close(fd)

    monkeypatch.setattr(os, "open", _racy_open)
    monkeypatch.setattr(os, "close", _track_close)
    assert unlock_broker.read_broker_token(token_file, env_key="TOKEN") is None
    assert opened_fds and set(opened_fds) <= set(closed_fds)


def test_abort_before_request_never_reconnects_over_plaintext(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.client
    import ssl

    token_file = tmp_path / "broker.env"
    token_file.write_text("TOKEN=never-send-in-plaintext\n", encoding="utf-8")

    accepted = 0
    received = bytearray()
    stop = threading.Event()
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(4)
    server.settimeout(0.2)
    port = server.getsockname()[1]

    def _accept_loop() -> None:
        nonlocal accepted
        try:
            while not stop.is_set():
                try:
                    client, _ = server.accept()
                except TimeoutError:
                    continue
                accepted += 1
                with client:
                    client.settimeout(0.3)
                    try:
                        chunk = client.recv(4096)
                        if chunk:
                            received.extend(chunk)
                    except OSError:
                        pass
        finally:
            server.close()

    class _FakeSSLContext:
        def wrap_socket(self, sock: socket.socket, **_kwargs: object) -> socket.socket:
            return sock

    real_request = http.client.HTTPConnection.request

    def _abort_then_request(
        self: unlock_broker._ManualHTTPConnection, *args: object, **kwargs: object,
    ) -> None:
        # Simulate _abort() clearing conn.sock between the timeout check and request().
        self.close()
        real_request(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ssl, "create_default_context", lambda: _FakeSSLContext())
    monkeypatch.setattr(
        unlock_broker._ManualHTTPConnection, "request", _abort_then_request,
    )

    thread = threading.Thread(target=_accept_loop, daemon=True)
    thread.start()
    try:
        cfg = unlock_broker.validate_unlock_broker_config({
            "url": f"https://127.0.0.1:{port}",
            "token_file": str(token_file),
            "token_env_key": "TOKEN",
            "timeout_seconds": 1.0,
        })
        assert unlock_broker.fetch_broker_password(cfg) is None
    finally:
        stop.set()
        thread.join(timeout=3)

    assert unlock_broker._ManualHTTPConnection.auto_open == 0
    assert accepted == 1
    assert b"never-send-in-plaintext" not in received


def test_stale_rendezvous_endpoint_rejected_and_token_not_sent_to_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_auth: list[str | None] = []
    stale_hits = 0

    class StaleHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal stale_hits
            stale_hits += 1
            seen_auth.append(self.headers.get("Authorization"))
            body = json.dumps({"password": "wrong-stale-service"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    class FallbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_auth.append(self.headers.get("Authorization"))
            body = json.dumps({"password": "fallback-ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    token_file = tmp_path / "remote.env"
    token_file.write_text("TOKEN=remote-secret-only\n", encoding="utf-8")

    with (
        _BrokerCaptureServer(StaleHandler) as stale_srv,
        _BrokerCaptureServer(FallbackHandler) as fb_srv,
    ):
        host_port = stale_srv.base_url.removeprefix("http://")
        stale_ep = rendezvous.Endpoint(
            transport="pipe",
            address=r"\\.\pipe\vault-broker",
            source="file",
            pid=999_999_999,
            alt=(rendezvous.Endpoint(transport="tcp", address=host_port, source="file"),),
        )
        monkeypatch.setattr(rendezvous, "read_endpoint", lambda *_a, **_kw: stale_ep)
        monkeypatch.setattr(rendezvous, "is_stale", lambda ep, **_kw: ep is stale_ep)
        cfg = unlock_broker.validate_unlock_broker_config({
            "rendezvous_app": "vault-broker",
            "local_fallback_url": fb_srv.base_url,
            "token_file": str(token_file),
            "token_env_key": "TOKEN",
        })
        assert unlock_broker.fetch_broker_password(cfg) == "fallback-ok"

    assert stale_hits == 0
    assert seen_auth == [None]


def test_rendezvous_same_url_preserves_authenticated_explicit_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_auth: list[str | None] = []

    expected_auth = "Bea" + "rer " + "expected-tok"

    class AuthRequiredHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            auth = self.headers.get("Authorization")
            seen_auth.append(auth)
            if auth != expected_auth:
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = json.dumps({"password": "authed-secret"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            return

    token_file = tmp_path / "broker.env"
    token_file.write_text("TOKEN=expected-tok\n", encoding="utf-8")

    with _BrokerCaptureServer(AuthRequiredHandler) as srv:
        host_port = srv.base_url.removeprefix("http://")
        ep = rendezvous.Endpoint(transport="tcp", address=host_port, source="file")
        monkeypatch.setattr(rendezvous, "read_endpoint", lambda *_a, **_kw: ep)
        cfg = unlock_broker.validate_unlock_broker_config({
            "rendezvous_app": "vault-broker",
            "url": srv.base_url,
            "token_file": str(token_file),
            "token_env_key": "TOKEN",
        })
        assert unlock_broker.fetch_broker_password(cfg) == "authed-secret"

    assert seen_auth == [None, expected_auth]



