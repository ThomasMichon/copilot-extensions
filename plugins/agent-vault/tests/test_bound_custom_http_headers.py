"""Fixture credentials exercise the actual curl custody boundary."""

from __future__ import annotations

import asyncio
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any

import pytest

from agent_vault import authenticated_curl as http
from agent_vault import cli, config
from agent_vault.http_bindings import BindingError, read_bindings

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("filesystem"),
    pytest.mark.effect("process"),
    pytest.mark.effect("network"),
]

_FIELDS = {"username": "fixture-key-with-distinct-mark", "password": "fixture-second-value"}
_HEADERS = {"X-API-Key": "username", "X-API-Secret": "password"}


def _policy(
    path: Path, url: str, headers: dict[str, str], *, allowed_methods: list[str] | None = None,
) -> None:
    path.write_text(json.dumps({
        "version": 1,
        "bindings": [{
            "url_prefix": url, "entry": "API/fixture", "scheme": "headers",
            "allow_injection": True, "headers": headers,
            **({"allowed_methods": allowed_methods} if allowed_methods is not None else {}),
        }],
    }), encoding="utf-8")


@pytest.mark.parametrize(
    ("url", "headers"),
    [
        ("http://example.test/api", _HEADERS),
        ("https://example.test/api", {"Host": "username"}),
        ("https://example.test/api", {"X-API-Key": "username", "x-api-key": "password"}),
        ("https://example.test/api", {"X-API-Key": "notes"}),
    ],
)
def test_invalid_header_policy_is_rejected(
    tmp_path: Path, url: str, headers: dict[str, str],
) -> None:
    policy = tmp_path / "bindings.json"
    _policy(policy, url, headers)
    with pytest.raises(BindingError):
        read_bindings(policy)


@pytest.mark.parametrize("field", ["username", "password"])
@pytest.mark.parametrize("value", ["", "bad\rheader", "bad\nheader", "bad\0header", "caf\u00e9"])
def test_unusable_fields_never_start_curl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsysbinary: pytest.CaptureFixture[bytes],
    field: str, value: str,
) -> None:
    policy = tmp_path / "bindings.json"
    url = "https://api.example.test/v1"
    _policy(policy, url, _HEADERS)
    monkeypatch.setattr(http, "binding_file", lambda: policy)
    monkeypatch.setattr(http, "curl_binary", lambda: "fixture-curl")
    monkeypatch.setattr(config, "resolve_context", lambda **_kwargs: None)
    monkeypatch.setattr(http, "read_credential", lambda args: SimpleNamespace(
        code=0, value=value if args.field == field else _FIELDS[args.field],
    ))

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("invalid mapped credentials reached curl")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    assert cli.main(["curl", "--", url]) == 2
    observed = capsysbinary.readouterr()
    assert not observed.out
    assert all(secret.encode() not in observed.err for secret in _FIELDS.values())
    if value:
        assert value.encode() not in observed.err


@pytest.mark.parametrize("excess", [0, 1])
def test_aggregate_header_limit_refuses_before_curl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsysbinary: pytest.CaptureFixture[bytes],
    excess: int,
) -> None:
    policy = tmp_path / "bindings.json"
    url = "https://api.example.test/v1"
    _policy(policy, url, _HEADERS)
    key = _FIELDS["username"]
    overhead = sum(len(name) + 2 for name in _HEADERS)
    value = "s" * (8192 - overhead - len(key) + excess)
    monkeypatch.setattr(http, "binding_file", lambda: policy)
    monkeypatch.setattr(http, "curl_binary", lambda: "fixture-curl")
    monkeypatch.setattr(config, "resolve_context", lambda **_kwargs: None)
    monkeypatch.setattr(http, "read_credential", lambda args: SimpleNamespace(
        code=0, value=key if args.field == "username" else value,
    ))
    sent = []

    async def execute(
        _arguments: Any, headers: http.HeaderPairs, _binary: str, _protected: list[str],
    ) -> http.CurlResult:
        sent.append(sum(len(name) + 2 + len(secret) for name, secret in headers))
        return http.CurlResult(b"ok", 200, 0)

    monkeypatch.setattr(http, "execute", execute)
    assert cli.main(["curl", "--", url]) == (2 if excess else 0)
    assert sent == ([] if excess else [8192])
    observed = capsysbinary.readouterr()
    assert key.encode() not in observed.out + observed.err
    assert value.encode() not in observed.out + observed.err


@pytest.mark.parametrize("outcome", [
    "safe", "method-scope", "echo-key", "echo-secret", "redirect", "missing",
])
def test_multiple_headers_reach_only_the_bound_target_and_are_never_exposed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsysbinary: pytest.CaptureFixture[bytes],
    caplog: pytest.LogCaptureFixture, outcome: str,
) -> None:
    try:
        http.curl_binary()
    except BindingError:
        pytest.skip("native curl unavailable")

    requests: list[tuple[str, str, str, str]] = []
    launched: list[bool] = []
    reads: list[str] = []
    policy = tmp_path / "bindings.json"
    monkeypatch.setattr(http, "binding_file", lambda: policy)
    monkeypatch.setattr(config, "resolve_context", lambda **_kwargs: None)

    def credential(args: SimpleNamespace) -> SimpleNamespace:
        reads.append(args.field)
        if outcome == "missing" and args.field == "password":
            return SimpleNamespace(code=1, value=None, warning=None)
        value = _FIELDS[args.field]
        print(value)
        logging.getLogger("fixture-vault-reader").error("%s", value)
        return SimpleNamespace(code=0, value=value, warning=value)

    monkeypatch.setattr(http, "read_credential", credential)
    original = asyncio.create_subprocess_exec

    async def launch(*argv: str, **kwargs: Any) -> asyncio.subprocess.Process:
        for value in _FIELDS.values():
            assert value not in json.dumps(argv)
            assert all(value not in text for text in kwargs["env"].values())
        assert "--config" in argv and "-" in argv
        launched.append(True)
        return await original(*argv, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    for field, value in _FIELDS.items():
        monkeypatch.setenv("FIXTURE_" + field.upper(), value)
    allowlisted = _HEADERS if outcome != "safe" else {**_HEADERS, "X-API-Extra": "username"}

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            self.do_GET()

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.do_GET()

        def do_GET(self) -> None:
            requests.append((
                self.command, self.path,
                self.headers.get("X-API-Key", ""), self.headers.get("X-API-Secret", ""),
            ))
            payload = {
                "echo-key": _FIELDS["username"].encode(),
                "echo-secret": _FIELDS["password"].encode(),
            }.get(outcome, b"safe response")
            self.send_response(302 if outcome == "redirect" else 200)
            if outcome == "redirect":
                self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def log_message(self, _format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        url = origin + "/api"
        _policy(policy, url, allowlisted, allowed_methods=["GET"] if outcome == "method-scope" else None)
        files = set(tmp_path.iterdir())
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            assert cli.main(["curl", "--", origin + "/elsewhere"]) == 2
            if outcome == "safe":
                assert cli.main([
                    "curl", "--", "-H", "x-API-EXTRA: supplied", origin + "/api",
                ]) == 2
            if outcome == "method-scope":
                assert cli.main(["curl", "--", "--data-raw", "sample", url]) == 2
            assert not reads and not launched and not requests
            capsysbinary.readouterr()
            code = cli.main(["curl", "--", url])
            if outcome == "method-scope":
                assert cli.main(["curl", "--", "-XPOST", "-XGET", url]) == 0
                assert cli.main(["curl", "--", "--head", "-XGET", url]) == 0
                _policy(policy, url, allowlisted, allowed_methods=["HEAD"])
                assert cli.main(["curl", "--", "--head", url]) == 0
                _policy(policy, url, allowlisted, allowed_methods=["POST"])
                assert cli.main(["curl", "--", "--data-raw", "sample", url]) == 0
        finally:
            server.shutdown()
            thread.join(timeout=5)
        assert not thread.is_alive() and set(tmp_path.iterdir()) == files
    observed = capsysbinary.readouterr()
    for value in _FIELDS.values():
        assert value.encode() not in observed.out + observed.err
        assert value not in caplog.text
    if outcome == "missing":
        assert code == 2 and not launched and not requests
    elif outcome == "method-scope":
        assert code == 0 and launched == [True] * 5
        assert requests == [
            (method, "/api", _FIELDS["username"], _FIELDS["password"])
            for method in ("GET", "GET", "GET", "HEAD", "POST")
        ]
    else:
        assert requests == [("GET", "/api", _FIELDS["username"], _FIELDS["password"])]
        assert launched == [True]
        assert (code, observed.out) == ((0, b"safe response") if outcome == "safe" else (2, b""))
