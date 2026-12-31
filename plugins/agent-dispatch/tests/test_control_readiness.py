"""Read-only control-authority readiness endpoint and CLI contract tests."""

from __future__ import annotations

import functools
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_dispatch import __main__ as cli_main
from agent_dispatch import config, control_readiness
from agent_dispatch.client import DispatchClient, DispatchError
from agent_dispatch.control_authority import ControlAuthority
from agent_dispatch.coordinator import create_app
from agent_dispatch.queue import TaskQueue


def _clear_dispatch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "AGENT_DISPATCH_URL",
        "AGENT_DISPATCH_TOKEN",
        "AGENT_DISPATCH_CONTROL_TOKEN",
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_SHARED_URL",
        "AGENT_DISPATCH_SHARED_TOKEN",
        "AGENT_DISPATCH_SHARED_TOKEN_COMMAND",
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_TASK_AUTHORITY",
        "AGENT_DISPATCH_FAILOVER_MACHINE",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_NO_AUTOSTART", "1")


def _asgi_client(app: Any) -> Any:
    """Bind DispatchClient to a live FastAPI app via TestClient's ASGI transport."""
    tc = TestClient(app)
    transport = tc._transport
    return tc, functools.partial(DispatchClient, transport=transport)


def _run_cli(
    argv: list[str],
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any], str]:
    tc, factory = _asgi_client(app)
    monkeypatch.setattr(cli_main, "DispatchClient", factory)
    with tc:
        rc = cli_main.main(["--url", "http://testserver", *argv])
    captured = capsys.readouterr()
    return rc, json.loads(captured.out), captured.err


# -- Direct endpoint guard & read-only behavior -------------------------------


def test_endpoint_guard_enforces_control_authority_without_mutations(tmp_path: Path) -> None:
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(queue, token="worker-data-tok", control_token="real-control-tok")
    events: list[dict[str, Any]] = []
    app.state.bus.publish = lambda ev: events.append(ev)

    with TestClient(app) as client:
        assert client.get("/health", headers={"Authorization": "Bearer worker-data-tok"}).json()[
            "control_readiness"
        ] == 1

        # Missing bearer -> 401
        assert client.get("/control-readiness").status_code == 401

        # Wrong bearer -> 401
        assert (
            client.get("/control-readiness", headers={"Authorization": "Bearer wrong"}).status_code
            == 401
        )

        # Ordinary worker/data bearer -> 403
        resp_worker = client.get(
            "/control-readiness", headers={"Authorization": "Bearer worker-data-tok"}
        )
        assert resp_worker.status_code == 403
        assert resp_worker.json()["detail"]["reason"] == "invalid_control_authority"

        # Task-scoped worker header -> 403 (route does not accept task authority)
        resp_task = client.get(
            "/control-readiness",
            headers={"X-Agent-Dispatch-Task-Scope": "bogus-scope-token"},
        )
        assert resp_task.status_code in {401, 403}

        # Authorized control bearer -> 200
        resp_ok = client.get(
            "/control-readiness", headers={"Authorization": "Bearer real-control-tok"}
        )
        assert resp_ok.status_code == 200
        body = resp_ok.json()
        assert body["ready"] is True
        assert body["authorized"] is True
        assert body["read_only"] is True
        assert "real-control-tok" not in resp_ok.text

        # Zero tasks, events, or queue mutations
        assert queue.list() == []
        assert events == []


def test_dispatch_client_control_readiness_uses_actual_control_header(tmp_path: Path) -> None:
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(queue, token="worker-tok", control_token="ctl-tok")
    tc, factory = _asgi_client(app)
    with tc:
        with factory(
            "http://testserver", token="worker-tok", control_token="ctl-tok"
        ) as ok_client:
            payload = ok_client.control_readiness()
            assert payload["ready"] is True
            assert payload["authorized"] is True

        with factory("http://testserver", token="worker-tok", control_token=None) as bad_client:
            with pytest.raises(DispatchError) as exc_info:
                bad_client.control_readiness()
            assert exc_info.value.status_code == 403


# -- CLI source precedence, authorization, and secret redaction ---------------


def test_cli_direct_and_command_authorized_and_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _clear_dispatch_env(monkeypatch)
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    secret = "super-secret-control-bearer-999"
    app = create_app(queue, token="worker-tok", control_token=secret)

    # 1. Direct env token
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN", secret)
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "should-not-run")
    with caplog.at_level(logging.DEBUG):
        rc, body, stderr = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 0
    assert body["ready"] is True
    assert body["authorized"] is True
    assert body["source"] == "direct"
    assert body["configured"] is True
    assert body["present"] is True
    assert body["server_control_configured"] is True
    assert body["status"] == "ready"
    assert secret not in json.dumps(body)
    assert secret not in stderr
    assert all(secret not in rec.getMessage() for rec in caplog.records)

    # 2. Command-backed token (real subprocess)
    monkeypatch.delenv("AGENT_DISPATCH_CONTROL_TOKEN")
    cmd = f'"{sys.executable}" -c "print({secret!r})"'
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", cmd)
    rc, body, stderr = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 0
    assert body["ready"] is True
    assert body["authorized"] is True
    assert body["source"] == "command"
    assert body["configured"] is True
    assert body["present"] is True
    assert body["status"] == "ready"
    assert secret not in json.dumps(body)
    assert cmd not in json.dumps(body)
    assert secret not in stderr

    # 3. Explicit --control-token overrides command
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "exit 99")
    rc, body, _ = _run_cli(
        ["--control-token", secret, "control-readiness"], app, monkeypatch, capsys
    )
    assert rc == 0
    assert body["source"] == "direct"
    assert body["authorized"] is True


def test_cli_distinguishes_missing_wrong_worker_and_unavailable_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_dispatch_env(monkeypatch)
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app_with_ctl = create_app(queue, token="worker-tok", control_token="ctl-tok")

    # Missing client control authority (even with ordinary worker token present)
    monkeypatch.setenv("AGENT_DISPATCH_TOKEN", "worker-tok")
    rc, body, _ = _run_cli(["control-readiness"], app_with_ctl, monkeypatch, capsys)
    assert rc == 1
    assert body["ready"] is False
    assert body["authorized"] is False
    assert body["source"] == "missing"
    assert body["configured"] is False
    assert body["present"] is False
    assert body["server_control_configured"] is True
    assert body["status"] == "missing_client_authority"

    # Ordinary worker bearer explicitly supplied as control token -> unauthorized (403)
    rc, body, _ = _run_cli(
        ["--control-token", "worker-tok", "control-readiness"],
        app_with_ctl,
        monkeypatch,
        capsys,
    )
    assert rc == 1
    assert body["ready"] is False
    assert body["authorized"] is False
    assert body["source"] == "direct"
    assert body["server_control_configured"] is True
    assert body["status"] == "unauthorized"

    # Wrong control token -> unauthorized (disambiguated via data token)
    rc, body, _ = _run_cli(
        ["--control-token", "wrong-ctl", "control-readiness"],
        app_with_ctl,
        monkeypatch,
        capsys,
    )
    assert rc == 1
    assert body["ready"] is False
    assert body["authorized"] is False
    assert body["server_control_configured"] is True
    assert body["status"] == "unauthorized"
    assert "wrong-ctl" not in json.dumps(body)

    # Server control authority NOT configured -> server_control_unavailable (distinct from wrong!)
    app_no_ctl = create_app(queue, token="worker-tok", control_token=None)
    rc, body, _ = _run_cli(
        ["--control-token", "some-ctl", "control-readiness"],
        app_no_ctl,
        monkeypatch,
        capsys,
    )
    assert rc == 1
    assert body["ready"] is False
    assert body["authorized"] is False
    assert body["server_control_configured"] is False
    assert body["status"] == "server_control_unavailable"
    assert body["retryable"] is False

    # Server control authority configured via failing command -> temporarily unavailable
    failing_auth = ControlAuthority(command="vault get", fetch=lambda _c: (None, "exited 1"))
    app_temp_unavail = create_app(queue, token="worker-tok", control_token=failing_auth)
    rc, body, _ = _run_cli(
        ["--control-token", "some-ctl", "control-readiness"],
        app_temp_unavail,
        monkeypatch,
        capsys,
    )
    failing_auth.close()
    assert rc == 1
    assert body["ready"] is False
    assert body["authorized"] is False
    assert body["server_control_configured"] is True
    assert body["status"] == "server_control_unavailable"
    assert body["retryable"] is True


def test_cli_command_failures_nonzero_empty_timeout_unparseable_redact_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_dispatch_env(monkeypatch)
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(queue, token="worker-tok", control_token="ctl-tok")

    # Nonzero exit leaking sensitive text on stdout/stderr must never echo it
    leaked = "LEAKED-TOKEN-VALUE-12345"
    nonzero_cmd = (
        f'"{sys.executable}" -c "import sys; print({leaked!r}); '
        f'print({leaked!r}, file=sys.stderr); sys.exit(2)"'
    )
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", nonzero_cmd)
    rc, body, stderr = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 1
    assert body["ready"] is False
    assert body["authorized"] is False
    assert body["source"] == "command"
    assert body["configured"] is True
    assert body["present"] is False
    assert body["status"] == "client_command_failed"
    assert "exited 2" in body["diagnostic"]
    assert leaked not in json.dumps(body)
    assert leaked not in stderr

    # Empty output
    empty_cmd = f'"{sys.executable}" -c "print(\'   \')"'
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", empty_cmd)
    rc, body, _ = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 1
    assert body["status"] == "client_command_failed"
    assert "produced no output" in body["diagnostic"]

    # Unparseable command
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", '"unterminated quote')
    rc, body, _ = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 1
    assert body["status"] == "client_command_failed"
    assert "unparseable command" in body["diagnostic"]

    # Timeout
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "slow-fetcher")
    monkeypatch.setattr(
        config,
        "run_token_command_detailed",
        lambda _cmd: (None, "timed out"),
    )
    rc, body, _ = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 1
    assert body["status"] == "client_command_failed"
    assert "timed out" in body["diagnostic"]


def test_cli_command_undecodable_binary_output_returns_redacted_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_dispatch_env(monkeypatch)
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(queue, token="worker-tok", control_token="ctl-tok")

    # Undecodable UTF-8 on stdout with exit 0 -> JSON failure, never a traceback
    bad_stdout_cmd = (
        f'"{sys.executable}" -c "import sys; sys.stdout.buffer.write(b\'\\xff\\xfe\\xfd\')"'
    )
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", bad_stdout_cmd)
    rc, body, stderr = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 1
    assert body["ready"] is False
    assert body["authorized"] is False
    assert body["source"] == "command"
    assert body["present"] is False
    assert body["status"] == "client_command_failed"
    assert "invalid UTF-8 output" in body["diagnostic"]
    assert stderr == ""

    # Undecodable bytes on stderr with valid UTF-8 token on stdout -> still succeeds
    good_with_bad_stderr_cmd = (
        f'"{sys.executable}" -c '
        '"import sys; sys.stderr.buffer.write(b\'\\xff\\xfe\'); print(\'ctl-tok\')"'
    )
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", good_with_bad_stderr_cmd)
    rc, body, _ = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 0
    assert body["ready"] is True
    assert body["authorized"] is True
    assert body["source"] == "command"


def test_cli_non_ascii_direct_and_command_credentials_return_redacted_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_dispatch_env(monkeypatch)
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(queue, token="worker-tok", control_token="ctl-tok")

    bad_direct = "secret-\u00e9-bearer"
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN", bad_direct)
    rc, body, stderr = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 1
    assert body["ready"] is False
    assert body["authorized"] is False
    assert body["source"] == "direct"
    assert body["configured"] is True
    assert body["present"] is False
    assert body["status"] == "unauthorized"
    assert "ASCII" in body["diagnostic"]
    assert bad_direct not in json.dumps(body, ensure_ascii=False)
    assert stderr == ""

    # Explicit --control-token with non-ASCII also fails cleanly without traceback
    monkeypatch.delenv("AGENT_DISPATCH_CONTROL_TOKEN")
    rc, body, stderr = _run_cli(
        ["--control-token", bad_direct, "control-readiness"], app, monkeypatch, capsys
    )
    assert rc == 1
    assert body["source"] == "direct"
    assert body["present"] is False
    assert body["status"] == "unauthorized"
    assert bad_direct not in json.dumps(body, ensure_ascii=False)
    assert stderr == ""

    # Command-backed non-ASCII UTF-8 output -> client_command_failed JSON, no traceback
    cmd = (
        f'"{sys.executable}" -c '
        '"import sys; sys.stdout.buffer.write(\'secret-\\u00e9-cmd\\n\'.encode(\'utf-8\'))"'
    )
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", cmd)
    rc, body, stderr = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 1
    assert body["ready"] is False
    assert body["authorized"] is False
    assert body["source"] == "command"
    assert body["configured"] is True
    assert body["present"] is False
    assert body["status"] == "client_command_failed"
    assert "non-ASCII" in body["diagnostic"]
    assert "secret-\u00e9-cmd" not in json.dumps(body, ensure_ascii=False)
    assert stderr == ""


def test_cli_central_authority_control_only_without_data_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_dispatch_env(monkeypatch)
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(queue, token="shared-worker-tok", control_token="shared-ctl-only")

    monkeypatch.setenv("AGENT_DISPATCH_TASK_AUTHORITY", "central")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "http://testserver")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_CONTROL_TOKEN", "shared-ctl-only")
    # Deliberately omit AGENT_DISPATCH_SHARED_TOKEN: control bearer alone suffices.
    tc, factory = _asgi_client(app)
    monkeypatch.setattr(cli_main, "DispatchClient", factory)
    with tc:
        rc = cli_main.main(["control-readiness"])
    captured = capsys.readouterr()
    body = json.loads(captured.out)
    assert rc == 0
    assert body["ready"] is True
    assert body["authorized"] is True
    assert body["source"] == "direct"
    assert body["status"] == "ready"
    assert captured.err == ""
    assert "shared-ctl-only" not in captured.out


def test_cli_shared_flag_uses_shared_control_env_and_never_reads_service_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_dispatch_env(monkeypatch)
    # Plant a service.env containing a real token: control-readiness must NEVER read it!
    install_dir = tmp_path / "install-root"
    install_dir.mkdir()
    (install_dir / "service.env").write_text(
        "AGENT_DISPATCH_CONTROL_TOKEN=service-env-secret\n", encoding="utf-8"
    )
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(install_dir))

    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(queue, token=None, control_token="service-env-secret")

    # Without explicit client env, service.env secret is NOT discovered
    rc, body, _ = _run_cli(["control-readiness"], app, monkeypatch, capsys)
    assert rc == 1
    assert body["source"] == "missing"
    assert body["authorized"] is False
    assert "service-env-secret" not in json.dumps(body)

    # With --shared, uses AGENT_DISPATCH_SHARED_CONTROL_TOKEN
    shared_app = create_app(queue, token="shared-worker", control_token="shared-ctl")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "http://testserver")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN", "shared-worker")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_CONTROL_TOKEN", "shared-ctl")
    tc, factory = _asgi_client(shared_app)
    monkeypatch.setattr(cli_main, "DispatchClient", factory)
    with tc:
        rc = cli_main.main(["--shared", "control-readiness"])
    body = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert body["ready"] is True
    assert body["authorized"] is True
    assert body["source"] == "direct"


def test_cli_unreachable_and_unsupported_endpoint_never_autostart(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _clear_dispatch_env(monkeypatch)
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN", "ctl-tok")
    monkeypatch.setattr(
        cli_main,
        "_ensure_local_coordinator",
        lambda *_a, **_k: pytest.fail("control-readiness must never auto-start a coordinator"),
    )

    # 404 unsupported endpoint
    def handle_404(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"}, request=request)

    monkeypatch.setattr(
        cli_main,
        "DispatchClient",
        functools.partial(DispatchClient, transport=httpx.MockTransport(handle_404)),
    )
    rc = cli_main.main(["--url", "http://127.0.0.1:9999", "control-readiness"])
    body = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert body["status"] == "endpoint_unsupported"

    # ConnectError unreachable coordinator
    def handle_connect_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(
        cli_main,
        "DispatchClient",
        functools.partial(DispatchClient, transport=httpx.MockTransport(handle_connect_error)),
    )
    rc = cli_main.main(["--url", "http://127.0.0.1:9999", "control-readiness"])
    body = json.loads(capsys.readouterr().out)
    assert rc == 1
    assert body["status"] == "coordinator_unreachable"
    assert body["retryable"] is True


def test_control_source_probe_repr_redacts_token_and_auth_header_not_masked() -> None:
    probe = control_readiness.ControlSourceProbe(
        source="direct", configured=True, present=True, token="secret-xyz"
    )
    assert "secret-xyz" not in repr(probe)
    headers = control_readiness._auth_headers("secret-xyz")
    assert headers == {"Authorization": "Bear" + "er secret-xyz"}
    assert "*" not in headers["Authorization"]


def test_run_token_command_detailed_uses_headless_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["argv"] = argv
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(argv, 0, "tok-val\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    tok, err = config.run_token_command_detailed("vault get entry")
    assert tok == "tok-val"
    assert err is None
    assert captured["argv"] == ["vault", "get", "entry"]
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
