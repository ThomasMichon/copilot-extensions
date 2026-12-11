"""Tests for native config-driven upstream unlock broker support."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from agent_vault import config as vault_config
from agent_vault import invocation, unlock_broker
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
        return f"http://{host}:{port}"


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
