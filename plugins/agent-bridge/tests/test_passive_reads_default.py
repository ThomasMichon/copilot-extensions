"""Synthetic regressions for default side-effect-free passive Bridge reads (#15977)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import __main__ as cli
from agent_bridge.client import BridgeClient, BridgeClientError, BridgeConnectionError
from agent_procutil import no_window_kwargs

PLUGIN = Path(__file__).resolve().parents[1]


def _spy_ensure(calls: list[str]) -> Any:
    def _record() -> bool:
        calls.append("called")
        return True

    return _record


def _make_empty_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, with_auth: bool = True) -> Path:
    cfg = tmp_path / "bridge-cfg"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.yaml").write_text("port: 0\nbind: 127.0.0.1\n", encoding="utf-8")
    if with_auth:
        (cfg / "auth.yaml").write_text("token: synthetic-token\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("AGENT_BRIDGE_INSTALL_DIR", str(cfg))
    monkeypatch.delenv("AGENT_BRIDGE_BASE_URL", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)
    monkeypatch.delenv("AGENT_BRIDGE_NO_ROUTING_TABLE", raising=False)
    return cfg


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "status"],
        ["status", "--json"],
        ["--json", "service", "status"],
        ["service", "status", "--json"],
        ["--json", "list", "--all-projects"],
        ["--json", "show", "workspace-a", "--all-projects"],
        ["--json", "potential-targets", "--all-projects"],
        ["--json", "sessions", "--owned-only"],
        ["--json", "targets"],
        ["--json", "live-sessions"],
        ["--json", "agents"],
        ["--json", "machines"],
        ["--json", "peek", "sess-1"],
        ["--json", "attention", "sess-1"],
        ["--project", "demo", "--json", "read", "sess-1"],
        ["--json", "result", "sess-1"],
        ["--json", "status", "sess-1"],
        ["--json", "status", "sess-1", "--full"],
        ["--json", "remote", "status", "host-a", "sess-1", "--caller-id", "c1"],
        ["--json", "live-sessions", "cli-mode", "status", "--worktree-id", "wt-1"],
        ["--json", "agent-show", "demo-agent"],
        ["--json", "acquisition-inspect", "deliv-1"],
        ["--json", "acquisition-readiness"],
    ],
)
def test_passive_reads_never_start_daemon_and_emit_structured_unavailable_json_when_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    """Without AGENT_BRIDGE_NO_ENSURE, passive reads never call _ensure_daemon and report unavailable JSON."""
    _make_empty_config(tmp_path, monkeypatch, with_auth=True)
    ensure_calls: list[str] = []
    monkeypatch.setattr(cli, "_ensure_daemon", _spy_ensure(ensure_calls))
    monkeypatch.setattr(cli, "_sender_repo", lambda: "demo")

    with pytest.raises(SystemExit) as raised:
        cli.main(argv)

    assert raised.value.code == 1
    assert ensure_calls == [], f"{argv} unexpectedly attempted to start daemon"
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["status"] == "unavailable"
    assert doc["reason"] == "not_running"
    assert doc["service"] == "agent-bridge"
    assert doc["ensured"] is False
    assert "not found" not in (captured.out + captured.err).lower()


def test_passive_read_without_auth_yaml_reports_not_provisioned_without_starting_daemon(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _make_empty_config(tmp_path, monkeypatch, with_auth=False)
    ensure_calls: list[str] = []
    monkeypatch.setattr(cli, "_ensure_daemon", _spy_ensure(ensure_calls))

    with pytest.raises(SystemExit) as raised:
        cli.main(["--json", "status"])

    assert raised.value.code == 1
    assert ensure_calls == []
    captured = capsys.readouterr()
    doc = json.loads(captured.out)
    assert doc["status"] == "unavailable"
    assert doc["reason"] == "not_provisioned"
    assert doc["ready"] is False
    assert doc["ensured"] is False
    assert "not found" not in (captured.out + captured.err).lower()


def test_passive_read_against_stale_or_explicit_route_fails_fast_as_unreachable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _make_empty_config(tmp_path, monkeypatch, with_auth=True)
    monkeypatch.setenv("AGENT_BRIDGE_BASE_URL", "http://127.0.0.1:1")
    ensure_calls: list[str] = []
    monkeypatch.setattr(cli, "_ensure_daemon", _spy_ensure(ensure_calls))

    # Both status and generic passive reads (e.g. list) preserve endpoint context -> unreachable,
    # bound the initial health probe timeout, and translate TimeoutError to structured JSON.
    for exc_factory in (
        lambda: BridgeConnectionError("connection refused"),
        lambda: TimeoutError("timed out waiting for headers"),
    ):
        def _failing_request(
            self: BridgeClient, method: str, path: str, *a: Any, **k: Any,
        ) -> Any:
            assert self._connect_grace == 0.0, "passive cold read must not sleep for 30s restart grace"
            if path == "/health":
                req_timeout = k.get("request_timeout")
                assert isinstance(req_timeout, (int, float)) and 0 < req_timeout <= 5.0
            raise exc_factory()

        monkeypatch.setattr(BridgeClient, "_request", _failing_request)
        for argv in (["--json", "status"], ["--json", "list", "--all-projects"]):
            with pytest.raises(SystemExit) as raised:
                cli.main(argv)

            assert raised.value.code == 1
            assert ensure_calls == []
            doc = json.loads(capsys.readouterr().out)
            assert doc["status"] == "unavailable"
            assert doc["reason"] == "unreachable"
            assert doc["ensured"] is False


@pytest.mark.parametrize(
    "error",
    [
        BridgeClientError(503, "carrier_unavailable"),
        OSError("connection reset by peer"),
    ],
    ids=["http-503", "os-error"],
)
def test_remote_events_initial_transport_failure_fails_fast_as_unreachable_without_retrying(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    attempts = 0

    class _UnavailableRemoteClient:
        _base = "http://127.0.0.1:54321"
        _forwarded_endpoint = None

        def stream_remote_events(self, *_a: Any, **_k: Any) -> Any:
            nonlocal attempts
            attempts += 1
            raise error

        def refresh_endpoint(self) -> None:
            pass

    monkeypatch.setattr(cli, "_get_client", lambda **_kw: _UnavailableRemoteClient())
    with pytest.raises(SystemExit) as raised:
        cli.main(["--json", "remote", "events", "host-a", "sess-1", "--caller-id", "c1"])
    assert raised.value.code == 1
    assert attempts == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "unavailable"
    assert doc["reason"] == "unreachable"
    assert doc["ensured"] is False


def test_no_ensure_suppresses_implicit_start_even_on_handlers_calling_default_get_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _make_empty_config(tmp_path, monkeypatch, with_auth=True)
    ensure_calls: list[str] = []
    monkeypatch.setattr(cli, "_ensure_daemon", _spy_ensure(ensure_calls))

    with pytest.raises(SystemExit) as raised:
        cli.main(["--no-ensure", "--json", "drain"])
    assert raised.value.code == 1
    assert ensure_calls == []
    doc = json.loads(capsys.readouterr().out)
    assert doc["status"] == "unavailable"
    assert doc["ensured"] is False


def test_require_available_under_no_ensure_honors_healthy_explicit_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_empty_config(tmp_path, monkeypatch, with_auth=True)
    monkeypatch.setenv("AGENT_BRIDGE_BASE_URL", "http://127.0.0.1:59999")
    monkeypatch.setenv("AGENT_BRIDGE_NO_ENSURE", "1")
    monkeypatch.setattr(cli, "_service_is_running", lambda: False)
    ensure_calls: list[str] = []
    monkeypatch.setattr(cli, "_ensure_daemon", _spy_ensure(ensure_calls))
    monkeypatch.setattr(
        BridgeClient,
        "assert_client_supported",
        lambda self: None,
    )

    client = cli._get_client(ensure=True, require_available=True)
    assert client._base == "http://127.0.0.1:59999"
    assert ensure_calls == []


def test_status_json_preserves_reachable_http_503_contract(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _DrainingClient:
        _base = "http://127.0.0.1:54321"
        _forwarded_endpoint = None

        def health(self) -> dict[str, Any]:
            raise BridgeClientError(503, "draining")

    monkeypatch.setattr(cli, "_get_client", lambda **_kw: _DrainingClient())
    with pytest.raises(SystemExit) as raised:
        cli.main(["--json", "status"])

    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert "draining" in captured.err


def test_explicit_ensure_opt_in_and_no_ensure_overrides_and_contradiction_rejection(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[dict[str, Any]] = []

    class _HealthyClient:
        _base = "http://127.0.0.1:54321"
        _forwarded_endpoint = None

        def health(self) -> dict[str, Any]:
            return {"status": "ok", "service": "agent-bridge", "version": "0.21.0.dev1", "ready": True}

        def list_bridges(self, **_kw: Any) -> dict[str, Any]:
            return {"version": 1, "bridges": [], "sources": {}, "complete": True}

        def list_targets(self, **_kw: Any) -> dict[str, Any]:
            return {"targets": [], "sources": {}}

        def daemon_supports(self, *_a: Any, **_kw: Any) -> bool:
            return False

        def get_result_snapshot(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"identity": {}, "state": {}}

        def live_questions(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"questions": []}

        def _request(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"relationship": None}

        def gc(self) -> dict[str, Any]:
            return {"enabled": True, "pruned_count": 0}

    def _record_get_client(**kwargs: Any) -> _HealthyClient:
        seen.append(dict(kwargs))
        return _HealthyClient()

    monkeypatch.setattr(cli, "_get_client", _record_get_client)
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)

    # 1. Default passive read -> ensure=False.
    cli.main(["status", "--json"])
    assert seen[-1]["ensure"] is False

    # 2. Explicit --ensure opt-in (before OR after verb) -> ensure=True.
    cli.main(["--ensure", "status", "--json"])
    assert seen[-1]["ensure"] is True
    cli.main(["status", "--ensure", "--json"])
    assert seen[-1]["ensure"] is True
    cli.main(["list", "--all-projects", "--ensure", "--json"])
    assert seen[-1]["ensure"] is True
    cli.main(["targets", "--ensure", "--json"])
    assert seen[-1]["ensure"] is True
    cli.main(["result", "sess-1", "--ensure", "--json"])
    assert seen[-1]["ensure"] is True
    cli.main(["--ensure", "--json", "questions", "sess-1"])
    assert seen[-1]["ensure"] is True
    cli.main(["--ensure", "--json", "relationship-inspect", "sess-1"])
    assert seen[-1]["ensure"] is True
    cli.main(["--json", "questions", "sess-1"])
    assert seen[-1]["ensure"] is False
    cli.main(["--json", "relationship-inspect", "sess-1"])
    assert seen[-1]["ensure"] is False

    # 3. Active lifecycle verb defaults to ensure=True, and --no-ensure opts out.
    cli.main(["--json", "gc"])
    assert seen[-1]["ensure"] is True
    cli.main(["--no-ensure", "--json", "gc"])
    assert seen[-1]["ensure"] is False

    # 4. Legacy AGENT_BRIDGE_NO_ENSURE=1 remains a hard veto over both active verbs and --ensure.
    monkeypatch.setenv("AGENT_BRIDGE_NO_ENSURE", "1")
    cli.main(["--ensure", "status", "--json"])
    assert seen[-1]["ensure"] is False
    cli.main(["--json", "gc"])
    assert seen[-1]["ensure"] is False
    monkeypatch.delenv("AGENT_BRIDGE_NO_ENSURE", raising=False)

    # 5. Contradictory flags across root + subparser are rejected before I/O.
    seen.clear()
    with pytest.raises(SystemExit) as bad:
        cli.main(["--no-ensure", "status", "--ensure"])
    assert bad.value.code == 2
    assert seen == []

    # 6. --no-ensure on explicit lifecycle action (service start) is rejected.
    with pytest.raises(SystemExit) as lifecycle_bad:
        cli.main(["--no-ensure", "service", "start"])
    assert lifecycle_bad.value.code == 2
    capsys.readouterr()


def test_shipped_runtime_gate_never_provisions_on_passive_reads_and_emits_json(
    tmp_path: Path,
) -> None:
    """Shipped entrypoint must not invoke installer/first-use driver on cold passive reads."""
    shell = "pwsh" if os.name == "nt" else "bash"
    host = shutil.which(shell)
    if host is None:
        pytest.skip(f"{shell} is unavailable")
    suffix = "ps1" if shell == "pwsh" else "sh"

    payload = tmp_path / "payload"
    scripts = payload / "scripts"
    context_scripts = scripts / "installation-context"
    context_scripts.mkdir(parents=True)
    (payload / "bin").mkdir()
    (payload / "plugin.json").write_text('{"name":"agent-bridge"}', encoding="utf-8")
    for rel in (
        "bin/agent-bridge.ps1" if shell == "pwsh" else "bin/agent-bridge",
        f"scripts/runtime-gate.{suffix}",
        "scripts/installation-context/json-query.awk",
    ):
        shutil.copyfile(PLUGIN / rel, payload / rel)
    shutil.copyfile(
        PLUGIN / f"scripts/resolve-runtime.{suffix}",
        scripts / f"resolve-runtime-original.{suffix}",
    )

    home = tmp_path / "home"
    home.mkdir()
    runtime = home / ".agent-bridge"
    status_file = tmp_path / "status.json"
    status_file.write_text(
        json.dumps({
            "status": "ready",
            "reason": "legacy",
            "actualMode": "legacy",
            "desiredMode": "legacy",
            "installGeneration": "fixture-gen",
            "runtimeRoot": str(runtime),
            "context": "",
            "marketplaceId": "",
            "legacy": {"root": str(runtime)},
        }),
        encoding="utf-8",
    )
    installer_marker = tmp_path / "installer-called"
    calls = tmp_path / "calls"

    if shell == "pwsh":
        (context_scripts / "installation-context.ps1").write_text(
            "param($Action,$PayloadRoot,$PluginId,$LegacyRoot,$Context,$DurableHome,"
            "$ExpectedPluginId,$ExpectedPayloadRoot)\n"
            "[IO.File]::AppendAllText($env:PROBE_CALLS, $Action + \"`n\")\n"
            "if ($Action -ceq 'status') { Get-Content -Raw -LiteralPath $env:PROBE_STATUS; $global:LASTEXITCODE=0 }\n"
            "else { [Console]::Error.WriteLine('PUBLICATION_SPY'); exit 53 }\n",
            encoding="utf-8",
        )
        (scripts / "resolve-runtime.ps1").write_text(
            "# Trace contract: normal/read-only/ready-v1\nparam($TraceMode)\n"
            "[IO.File]::AppendAllText($env:PROBE_CALLS, 'resolver:' + $TraceMode + \"`n\")\n"
            ". (Join-Path $PSScriptRoot 'resolve-runtime-original.ps1') -TraceMode $TraceMode\n",
            encoding="utf-8",
        )
        (scripts / "install.ps1").write_text(
            "[IO.File]::WriteAllText($env:PROBE_INSTALLER,'called'); exit 91\n",
            encoding="utf-8",
        )
        base_cmd = [host, "-NoProfile", "-NonInteractive", "-File", str(payload / "bin/agent-bridge.ps1")]
    else:
        (context_scripts / "installation-context.sh").write_text(
            'printf "%s\\n" "$1" >> "$PROBE_CALLS"\n'
            'if [[ "$1" == status ]]; then cat "$PROBE_STATUS"; else printf "PUBLICATION_SPY\\n" >&2; exit 53; fi\n',
            encoding="utf-8",
        )
        (scripts / "resolve-runtime.sh").write_text(
            '# Trace contract: normal/read-only/ready-v1\n'
            'printf "resolver:%s\\n" "$AGENT_RT_RESOLVE_TRACE_MODE" >> "$PROBE_CALLS"\n'
            '. "$AGENT_BRIDGE_PAYLOAD_ROOT/scripts/resolve-runtime-original.sh"\n',
            encoding="utf-8",
        )
        (scripts / "install.sh").write_text('touch "$PROBE_INSTALLER"; exit 91\n', encoding="utf-8")
        base_cmd = [host, str(payload / "bin/agent-bridge")]

    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("AGENT_BRIDGE_", "AGENT_RT_", "COPILOT_EXTENSIONS_", "UPDATE_DRIVER_"))
        and key not in {"PYTHONPATH", "PYTHONHOME", "COPILOT_PLUGIN_ROOT"}
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        COPILOT_HOME=str(home / ".copilot"),
        PROBE_CALLS=str(calls),
        PROBE_STATUS=str(status_file),
        PROBE_INSTALLER=str(installer_marker),
    )

    for argv, extra_env, expect_json in (
        (["--json", "status"], {}, True),
        (["service", "status", "--json"], {}, True),
        (["list", "--all-projects", "--json"], {}, True),
        (["--json", "agent-show", "demo-agent"], {}, True),
        (["--json", "live-sessions", "cli-mode", "status", "--worktree-id", "wt-1"], {}, True),
        (["--json", "show", "--all-projects", "--", "--ensure"], {}, True),
        (["--json", "sessions", "--format", "jsonl"], {}, True),
        (["--json", "--ensure", "status"], {"AGENT_BRIDGE_NO_ENSURE": "1"}, True),
        (["--json", "list-sessions"], {}, True),
        (["--json", "session-list"], {}, True),
        (["--json", "session-peek", "sess-1"], {}, True),
        (["--json", "session", "list"], {}, True),
        (["--json", "session", "read", "sess-1"], {}, True),
        (["--json", "questions"], {}, True),
        (["--json", "claim-status", "wt-1"], {}, True),
        (["--json", "relationship-inspect", "wt-1"], {}, True),
        (["carrier", "--stdio"], {}, False),
    ):
        calls.write_text("", encoding="utf-8")
        res = subprocess.run(
            [*base_cmd, *argv],
            cwd=tmp_path,
            env={**env, **extra_env},
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            **no_window_kwargs(),
        )
        assert res.returncode == 1, f"{argv}: {res.stdout}\n{res.stderr}"
        assert not installer_marker.exists()
        assert not runtime.exists()
        assert "PUBLICATION_SPY" not in res.stderr
        assert "resolver:read-only" in calls.read_text(encoding="utf-8")
        if expect_json:
            doc = json.loads(res.stdout)
            assert doc["status"] == "unavailable"
            assert doc["reason"] == "runtime_not_provisioned"
            assert doc["ensured"] is False

    # Cold pending-queue preserves its command-specific schema/version and exit 3
    # both with and without --json.
    for pq_argv in (
        ["pending-queue", "native-1", "--worktree-id", "wt-1"],
        ["pending-queue", "native-1", "--worktree-id", "wt-1", "--json"],
    ):
        calls.write_text("", encoding="utf-8")
        pq_res = subprocess.run(
            [*base_cmd, *pq_argv],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            **no_window_kwargs(),
        )
        assert pq_res.returncode == 3, f"{pq_argv}: {pq_res.stdout}\n{pq_res.stderr}"
        assert not installer_marker.exists()
        assert not runtime.exists()
        pq_doc = json.loads(pq_res.stdout)
        assert pq_doc["schema"] == "agent-bridge.pending-queue"
        assert pq_doc["version"] == 1
        assert pq_doc["status"] == "unavailable"
        assert pq_doc["reason"] == "runtime_not_provisioned"

    # Abbreviated --no-ens stays passive even on an active verb (never provisions).
    calls.write_text("", encoding="utf-8")
    no_ens_send = subprocess.run(
        [*base_cmd, "--no-ens", "send", "fixture-session", "fixture-prompt"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        **no_window_kwargs(),
    )
    assert no_ens_send.returncode == 1
    assert not installer_marker.exists()
    assert "PUBLICATION_SPY" not in no_ens_send.stderr

    # Abbreviated --ens on a passive read and post-verb --ensure on session-list aliases
    # opt into the provisioning-capable path.
    for opt_in_argv in (
        ["--ens", "status"],
        ["list-sessions", "--ensure"],
        ["session-list", "--ensure"],
        ["session", "list", "--ensure"],
    ):
        calls.write_text("", encoding="utf-8")
        ens_res = subprocess.run(
            [*base_cmd, *opt_in_argv],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            **no_window_kwargs(),
        )
        assert ens_res.returncode in {3, 53}, f"{opt_in_argv}: {ens_res.stdout}\n{ens_res.stderr}"
        assert "PUBLICATION_SPY" in ens_res.stderr

    # On PowerShell, two successive invocations in ONE process must not leak
    # AGENT_BRIDGE_NO_ENSURE=1 from a passive call into a subsequent --ensure call.
    if shell == "pwsh":
        script_path = payload / "bin/agent-bridge.ps1"
        two_calls = subprocess.run(
            [
                host,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"& '{script_path}' --json status | Out-Null; "
                "Write-Output ('LEAK=' + ($env:AGENT_BRIDGE_NO_ENSURE ?? 'unset')); "
                f"& '{script_path}' --ensure status",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            **no_window_kwargs(),
        )
        assert "LEAK=unset" in two_calls.stdout
        assert "PUBLICATION_SPY" in two_calls.stderr

    # Post-verb --e on `resume` abbreviates `--effort`, NOT `--ensure`: must NOT exit 2.
    calls.write_text("", encoding="utf-8")
    resume_effort = subprocess.run(
        [*base_cmd, "--no-ensure", "resume", "sess-1", "--e", "high"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        **no_window_kwargs(),
    )
    assert resume_effort.returncode == 1, resume_effort.stdout + resume_effort.stderr
    assert not installer_marker.exists()
    assert "mutually exclusive" not in resume_effort.stderr

    # Active lifecycle opt-out (--no-ensure service start) exits 2 before runtime lookup.
    bad_lifecycle = subprocess.run(
        [*base_cmd, "--no-ensure", "service", "start"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=20,
        **no_window_kwargs(),
    )
    assert bad_lifecycle.returncode == 2
    assert not installer_marker.exists()
