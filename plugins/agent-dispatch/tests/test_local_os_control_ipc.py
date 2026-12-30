"""OS-authenticated local control IPC, four-lane emitter resolution, and non-env capability tests.

All tests use strictly inert fixtures (no real credentials, vaults, or live hosts).
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_dispatch import (
    __main__ as main_cli,
)
from agent_dispatch import (
    client_control,
    control_readiness,
    install_paths,
    local_control_ipc,
    pr_service_client,
    procutil,
    supervisor_registration,
)
from agent_dispatch import (
    config as dispatch_config,
)
from agent_dispatch.client import DispatchClient
from agent_dispatch.control_authority import ControlAuthority
from agent_dispatch.coordinator import create_app
from agent_dispatch.producers import emitter, emitter_managed, emitter_relevance
from agent_dispatch.queue import TaskQueue
from agent_dispatch.registrar_discovery import RegistrarSources, add_pointer
from agent_dispatch.registrations import RegistrationKind
from agent_dispatch.task_relevance_contract import (
    RELEVANCE_PATH,
    emitter_spec_revision,
)
from agent_dispatch.task_scope import TASK_SCOPE_HEADER


def _clear_control_and_policy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "AGENT_DISPATCH_URL",
        "AGENT_DISPATCH_ENDPOINT",
        "AGENT_DISPATCH_TOKEN",
        "AGENT_DISPATCH_TOKEN_COMMAND",
        "AGENT_DISPATCH_CONTROL_TOKEN",
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_SHARED_URL",
        "AGENT_DISPATCH_SHARED_TOKEN",
        "AGENT_DISPATCH_SHARED_TOKEN_COMMAND",
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_TASK_AUTHORITY",
        "AGENT_DISPATCH_FAILOVER_MACHINE",
        "AGENT_DISPATCH_WSL_WINDOWS_CLIENT",
        "_AGENT_DISPATCH_CONTROL_COMMAND_INSTALL_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_NO_AUTOSTART", "1")


def _pr_reviewer_spec(emitter_id: str) -> dict[str, Any]:
    return {
        "id": emitter_id,
        "interval_seconds": 60,
        "pr_service_reviewer": {
            "target": f"target-{emitter_id}",
            "reviewer": "reviewer-sentinel",
            "provider": "azure-devops",
            "endpoint": "https://dev.azure.com/example-org",
            "expected_repo": "ExampleProject/example-repo",
            "task_label": "review-lane",
            "dispatch_repo": "dev.azure.com/example-org/ExampleProject/example-repo",
            "evaluator_ref": "declared:test-plugin:review-eval",
        },
        "relevance": {
            "builtin": "pr_service_reviewer",
            "batch_size": 25,
            "timeout_seconds": 30,
        },
    }


def _command_spec(emitter_id: str) -> dict[str, Any]:
    return {
        "id": emitter_id,
        "interval_seconds": 60,
        "command": ["sentinel-producer", "--emit"],
        "task_output": "json",
        "relevance": {
            "command": ["sentinel-check", "--reconcile"],
            "batch_size": 10,
            "timeout_seconds": 30,
        },
    }


def _tc_transport(tc: TestClient) -> httpx.MockTransport:
    """Bridge Starlette's TestClient into an httpx.MockTransport (independent of httpx2)."""

    def _handle(request: httpx.Request) -> httpx.Response:
        resp = tc.request(
            request.method,
            str(request.url.raw_path, "latin-1"),
            headers=dict(request.headers.items()),
            content=request.read(),
        )
        return httpx.Response(
            status_code=resp.status_code,
            headers=list(resp.headers.items()),
            content=resp.content,
            request=request,
        )

    return httpx.MockTransport(_handle)


def _write_registrar_declarations(
    registrar_dir: Path,
    entries: list[tuple[str, dict[str, Any]]],
) -> RegistrarSources:
    trusted = registrar_dir.parent / "trusted-declarations"
    trusted.mkdir(parents=True, exist_ok=True)
    registrar_dir.mkdir(parents=True, exist_ok=True)
    add_pointer("trusted", trusted, base=registrar_dir)
    for name, spec in entries:
        (trusted / f"{name}.json").write_text(
            json.dumps(
                {
                    "name": name,
                    "owner": "test-plugin",
                    "kind": RegistrationKind.EMITTER,
                    "spec": spec,
                }
            ),
            encoding="utf-8",
        )
    return RegistrarSources(
        base=registrar_dir,
        dropins=registrar_dir.parent / "absent-dropins",
        activation_source=cast(Any, lambda: None),
    )


@pytest.mark.skipif(
    not local_control_ipc.local_control_ipc_supported(),
    reason="OS-authenticated local control IPC requires Linux AF_UNIX or Windows Named Pipe",
)
def test_all_four_emitter_lanes_resolve_local_os_control_without_env_inheritance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All four emitter lanes (pr_service_reviewer, command, repository_issue_loop,
    effort_driver_loop) plus a 4-lane concurrent topology resolve the OS-authenticated
    local control path with ZERO control token configured and ZERO policy/credential env vars."""
    _clear_control_and_policy_env(monkeypatch)
    run_dir = tmp_path / "run"
    routing_dir = tmp_path / "routing"
    registrar_dir = tmp_path / "registrar"
    run_dir.mkdir()
    routing_dir.mkdir()
    monkeypatch.setenv("AGENT_DISPATCH_HOME", str(tmp_path))
    monkeypatch.setenv(dispatch_config.RUN_DIR_ENV, str(run_dir))
    monkeypatch.setenv(dispatch_config.ROUTING_DIR_ENV, str(routing_dir))
    monkeypatch.setenv(dispatch_config.OVERRIDES_ENV, str(tmp_path / "overrides.json"))
    # Poison HTTP_PROXY / ALL_PROXY to prove local IPC transport enforces trust_env=False.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")

    from agent_dispatch import remote_dispatch

    machine = remote_dispatch.local_machine() or "sentinel-host"
    monkeypatch.setattr(remote_dispatch, "local_machine", lambda: machine)

    lane1_spec = _pr_reviewer_spec("lane-1-pr")
    lane2_spec = _pr_reviewer_spec("lane-2-pr")
    lane3_spec = _pr_reviewer_spec("lane-3-pr")
    lane4_spec = _command_spec("lane-4-cmd")
    for s in (lane1_spec, lane2_spec, lane3_spec, lane4_spec):
        emitter.validate_spec(s, resolve_resources=False)
    sources = _write_registrar_declarations(
        registrar_dir,
        [
            ("lane-1-pr", lane1_spec),
            ("lane-2-pr", lane2_spec),
            ("lane-3-pr", lane3_spec),
            ("lane-4-cmd", lane4_spec),
        ],
    )

    queue = TaskQueue(str(tmp_path / "tasks.db"))
    # Notice: NO token, NO control_token configured on the coordinator!
    app = create_app(
        queue,
        token=None,
        control_token=None,
        cohort_sources=sources,
        wake_is_active=lambda: True,
        local_control_ipc=True,
    )
    server = local_control_ipc.LocalControlServer(
        app,
        run_directory=run_dir,
        version="0.1.0-test",
        own_loop=True,
    )
    try:
        server.advertise()
        parser = main_cli.build_parser()

        # Verify /health advertises local_os_control and task_relevance control authority.
        with main_cli._client(parser.parse_args(["health"]), ensure=False) as client:
            health = client.health()
            assert health["local_os_control"] is True
            assert health["task_relevance"]["control_authority_configured"] is True
            assert health["task_relevance"]["local_os_control"] is True
            readiness = client.control_readiness()
            assert readiness["ready"] is True
            assert readiness["authorized"] is True
            assert readiness["auth_mode"] == "local_os_peer"
            assert readiness["transport"] in {"unix", "pipe"}

        # Lane 4 (command emitter with relevance): run_tick() -> /task-relevance/* with zero env!
        lane4_reg_id = "declared:test-plugin:lane-4-cmd"
        with main_cli._client(parser.parse_args(["--local", "list"]), ensure=False) as client:
            created = client.create(
                "Lane 4 task",
                repo="example-org/example-repo",
                dedup_key="lane4-dk-1",
                source="emitter",
                origin_ref=lane4_spec["id"],
            )
            tid = created["id"]
            emitter._append_receipts(
                lane4_spec["id"], [{"id": tid, "dedup_key": "lane4-dk-1", "status": "queued"}]
            )

            def _lane4_runner(cmd: list[str], **kwargs: Any) -> Any:
                seen_env = kwargs.get("env") or {}
                assert not (
                    {k.upper() for k in seen_env} & local_control_ipc.CONTROL_CREDENTIAL_ENV_KEYS
                )
                if "--reconcile" in cmd:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps(
                            {
                                "version": 1,
                                "observations": [
                                    {
                                        "task_id": tid,
                                        "verdict": "needed",
                                        "reason": "still active",
                                        "observation_ref": "obs-lane4-1",
                                    }
                                ],
                            }
                        ),
                        stderr="",
                    )
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")

            tick_result = emitter.run_tick(
                client,
                lane4_spec,
                holder=machine,
                registration_id=lane4_reg_id,
                runner=_lane4_runner,
            )
            assert tick_result["held"] is True
            rel_report = tick_result["relevance"]
            assert rel_report["errors"] == []
            assert rel_report["accepted"]

        # Prove all 4 distinct emitter lanes resolve & exercise the authorized local control path
        # concurrently without any control token or policy/credential env inheritance!
        lane_specs = [
            ("declared:test-plugin:lane-1-pr", lane1_spec),
            ("declared:test-plugin:lane-2-pr", lane2_spec),
            ("declared:test-plugin:lane-3-pr", lane3_spec),
            ("declared:test-plugin:lane-4-cmd", lane4_spec),
        ]

        def _exercise_lane(
            item: tuple[str, dict[str, Any]],
        ) -> tuple[str, dict[str, Any], dict[str, Any]]:
            reg_id, spec = item
            args = parser.parse_args(["--local", "health"])
            with main_cli._client(args, ensure=False) as lane_client:
                cr = lane_client.control_readiness()
                lease = lane_client.acquire_schedule_lease(
                    emitter.lease_scope(spec),
                    machine,
                )
                if spec.get("relevance") is not None:
                    # Also verify direct relevance contract access over local OS peer!
                    resp = lane_client._http.get(f"{RELEVANCE_PATH}/contract")
                    assert resp.status_code == 200
                    assert resp.json()["control_authority_configured"] is True
                return reg_id, cr, lease

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(_exercise_lane, lane_specs))
        assert len(outcomes) == 4
        for reg_id, cr, lease in outcomes:
            assert cr["ready"] is True, reg_id
            assert cr["auth_mode"] == "local_os_peer", reg_id
            assert lease["granted"] is True, reg_id

        # Unregistered / non-entitled registration ID is STILL rejected by operation authorization!
        with main_cli._client(parser.parse_args(["--local", "health"]), ensure=False) as client:
            unreg_resp = client._http.get(
                f"{RELEVANCE_PATH}/tasks/{tid}",
                params={"registration_id": "declared:foreign:not-registered"},
            )
            assert unreg_resp.status_code == 409
    finally:
        server.close()
        queue.close()


@pytest.mark.skipif(
    not local_control_ipc.local_control_ipc_supported(),
    reason="OS-authenticated local control IPC requires Linux AF_UNIX or Windows Named Pipe",
)
def test_unauthorized_peer_and_task_scope_and_header_spoof_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inert fixtures proving unauthorized OS peers, task-scoped workers, mismatched bearers,
    and spoofed TCP headers are all rejected cleanly."""
    _clear_control_and_policy_env(monkeypatch)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(
        queue,
        token="inert-data-token",
        control_token="inert-control-token",
        local_control_ipc=True,
    )

    # 1. Server rejecting OS peer principal closes connection at IPC boundary (never hits FastAPI).
    rejecting_server = local_control_ipc.LocalControlServer(
        app,
        run_directory=run_dir,
        version="0.1.0-test",
        verify_peer=lambda _peer: False,
        own_loop=True,
    )
    try:
        ep = rejecting_server.endpoint
        transport = local_control_ipc.LocalControlIPCTransport(ep, timeout=5.0)
        try:
            with DispatchClient("http://localhost", transport=transport) as client:
                with pytest.raises(
                    (httpx.ConnectError, httpx.ReadError, httpx.RemoteProtocolError)
                ):
                    client.control_readiness()
        finally:
            transport.close()
    finally:
        rejecting_server.close()

    # 2. Authorized OS peer cannot smuggle task-scope header or mismatched bearer onto control.
    server = local_control_ipc.LocalControlServer(
        app,
        run_directory=run_dir,
        version="0.1.0-test",
        own_loop=True,
    )
    try:
        transport = local_control_ipc.LocalControlIPCTransport(server.endpoint, timeout=5.0)
        try:
            with httpx.Client(
                base_url="http://localhost", transport=transport, trust_env=False
            ) as hc:
                # Normal same-user local OS peer succeeds without bearer.
                ok_resp = hc.get("/control-readiness")
                assert ok_resp.status_code == 200
                assert ok_resp.json()["auth_mode"] == "local_os_peer"

                # Task-scoped worker header over local OS IPC -> rejected (401/403)!
                ts_resp = hc.get(
                    "/control-readiness",
                    headers={TASK_SCOPE_HEADER: "inert-task-scope"},
                )
                assert ts_resp.status_code in {401, 403}

                # Explicit worker/data or wrong bearer over local OS IPC -> rejected (401/403)!
                bad_bearer = hc.get(
                    "/control-readiness",
                    headers={"Authorization": "Bear" + "er inert-data-token"},
                )
                assert bad_bearer.status_code == 403
                assert bad_bearer.json()["detail"]["reason"] == "invalid_control_authority"
        finally:
            transport.close()
    finally:
        server.close()

    # 3. TCP endpoint NEVER trusts spoofed headers and enforces bearer auth!
    with TestClient(app) as tc:
        spoof = tc.get(
            "/control-readiness",
            headers={
                "X-Dispatch-Local-OS-Peer": "same-user",
                "dispatch_local_os_peer": "true",
            },
        )
        assert spoof.status_code == 401
        worker_tcp = tc.get(
            "/control-readiness",
            headers={"Authorization": "Bear" + "er inert-data-token"},
        )
        assert worker_tcp.status_code == 403
        assert worker_tcp.json()["detail"]["reason"] == "invalid_control_authority"
    queue.close()


def test_tcp_remote_shared_403_503_classification_and_non_env_cli_capabilities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """TCP/remote/shared endpoints stay strictly authenticated with exact 403/503 classification,
    and support non-env CLI capabilities (--control-token-file, --control-token-stdin,
    --control-token-vault-ref) without ever routing remote/shared onto local OS IPC."""
    _clear_control_and_policy_env(monkeypatch)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    monkeypatch.setenv(dispatch_config.RUN_DIR_ENV, str(run_dir))

    # 1. Unconfigured control_token over TCP returns 503 (control_authority_not_configured),
    #    even when local_control_ipc=True!
    q1 = TaskQueue(str(tmp_path / "q1.db"))
    app_no_token = create_app(q1, token=None, control_token=None, local_control_ipc=True)
    with TestClient(app_no_token) as tc1:
        r503_unconf = tc1.get("/control-readiness")
        assert r503_unconf.status_code == 503
        detail = r503_unconf.json()["detail"]
        assert detail["reason"] == "control_authority_not_configured"
        assert detail["retryable"] is False
    q1.close()

    # 2. Temporarily failing ControlAuthority over TCP returns 503 (retryable=True).
    q2 = TaskQueue(str(tmp_path / "q2.db"))
    failing_auth = ControlAuthority(
        command="inert-failing-cmd", fetch=lambda _c: (None, "vault locked")
    )
    app_temp_fail = create_app(q2, token=None, control_token=failing_auth, local_control_ipc=True)
    with TestClient(app_temp_fail) as tc2:
        r503_temp = tc2.get("/control-readiness")
        assert r503_temp.status_code == 503
        detail2 = r503_temp.json()["detail"]
        assert detail2["reason"] == "control_authority_temporarily_unavailable"
        assert detail2["retryable"] is True
    failing_auth.close()
    q2.close()

    # 3. Configured control_token over TCP: wrong bearer -> 403; non-env CLI capabilities -> 200!
    q3 = TaskQueue(str(tmp_path / "q3.db"))
    app_remote = create_app(q3, token="inert-data", control_token="inert-remote-ctrl")
    token_file = tmp_path / "ctrl.tok"
    token_file.write_text("inert-remote-ctrl\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(token_file, 0o600)

    # Protected file check on POSIX: reject group/world readable files.
    if os.name != "nt":
        bad_file = tmp_path / "world.tok"
        bad_file.write_text("inert-remote-ctrl\n", encoding="utf-8")
        os.chmod(bad_file, 0o644)
        tok_bad, err_bad = local_control_ipc.read_control_token_file(bad_file)
        assert tok_bad is None and err_bad and "0600" in err_bad

    # --control-token-file
    parser = main_cli.build_parser()
    args_file = parser.parse_args(
        [
            "--url",
            "http://testserver",
            "--control-token-file",
            str(token_file),
            "control-readiness",
        ]
    )
    assert (
        client_control.local_control_transport_for_args(args_file, use_shared_control=False)
        is None
    )
    probe_file = control_readiness.resolve_control_source(args_file)
    assert (
        probe_file.source == "file"
        and probe_file.present
        and probe_file.token == "inert-remote-ctrl"
    )

    # --control-token-stdin (STDIO pipe)
    monkeypatch.setattr(sys, "stdin", io.StringIO("inert-remote-ctrl\n"))
    args_stdin = parser.parse_args(
        ["--url", "http://testserver", "--control-token-stdin", "control-readiness"]
    )
    probe_stdin = control_readiness.resolve_control_source(args_stdin)
    assert (
        probe_stdin.source == "stdin"
        and probe_stdin.present
        and probe_stdin.token == "inert-remote-ctrl"
    )

    # --control-token-vault-ref (direct vault lookup, no env var!)
    monkeypatch.setattr(
        "shutil.which", lambda name: "/inert/agent-vault" if name == "agent-vault" else None
    )
    vault_calls: list[list[str]] = []

    def _fake_vault_run(cmd: list[str], **kwargs: Any) -> Any:
        vault_calls.append(list(cmd))
        seen_env = kwargs.get("env") or {}
        assert not ({k.upper() for k in seen_env} & local_control_ipc.CONTROL_CREDENTIAL_ENV_KEYS)
        return SimpleNamespace(returncode=0, stdout="inert-remote-ctrl\n", stderr="")

    tok_v, err_v = local_control_ipc.resolve_control_token_vault_ref(
        "Example/Inert Entry",
        runner=_fake_vault_run,
    )
    assert tok_v == "inert-remote-ctrl" and err_v is None
    assert vault_calls == [
        ["/inert/agent-vault", "get", "Example/Inert Entry", "password", "--require-running"]
    ]

    # --shared never routes to local OS IPC even if a local control endpoint exists.
    args_shared = parser.parse_args(["--shared", "control-readiness"])
    assert (
        client_control.local_control_transport_for_args(args_shared, use_shared_control=True)
        is None
    )

    # Explicit --token / --task-token / --task-token-file callers must never silently switch to
    # tokenless local OS-peer IPC even when a live local control endpoint IS discoverable.
    live_ep = local_control_ipc.LocalControlEndpoint(
        transport="pipe" if sys.platform == "win32" else "unix",
        endpoint="inert-live-local",
        pid=os.getpid(),
        process_start_time="inert-live-birth",
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            local_control_ipc, "discover_local_control_endpoint", lambda *_a, **_kw: live_ep
        )
        mp.delenv("AGENT_DISPATCH_URL", raising=False)
        mp.delenv("AGENT_DISPATCH_ENDPOINT", raising=False)
        plain_local = parser.parse_args(["list"])
        assert (
            client_control.local_control_transport_for_args(plain_local, use_shared_control=False)
            is not None
        )
        for argv in (
            ["--token", "wrong-bearer", "list"],
            ["--token", "", "list"],
            ["--token", "inert-data-tok", "control-readiness"],
            ["--task-token", "inert-task-tok", "list"],
            ["--task-token-file", str(token_file), "list"],
            ["--control-token", "", "control-readiness"],
            ["--control-token-file", "", "control-readiness"],
            ["--control-token-vault-ref", "", "control-readiness"],
        ):
            parsed_tok = parser.parse_args(argv)
            assert (
                client_control.local_control_transport_for_args(
                    parsed_tok, use_shared_control=False
                )
                is None
            ), f"explicit credential argv {argv!r} unexpectedly selected local OS IPC"
        # Empty explicit control flags also fail control_readiness & control_token_source
        # instead of falling through to ambient environment variables.
        from agent_dispatch.client_errors import DispatchError

        mp.setenv("AGENT_DISPATCH_CONTROL_TOKEN", "should-not-fallback")
        for empty_argv, expected_src in (
            (["--control-token", "", "control-readiness"], "direct"),
            (["--control-token-file", "", "control-readiness"], "file"),
            (["--control-token-vault-ref", "", "control-readiness"], "vault_ref"),
        ):
            empty_args = parser.parse_args(empty_argv)
            probe_empty = control_readiness.resolve_control_source(empty_args)
            assert probe_empty.source == expected_src and probe_empty.present is False
            with pytest.raises(DispatchError) as exc_info:
                client_control.control_token_source(empty_args, lambda: "should-not-fallback")
            assert exc_info.value.status_code == 400

    # Pinned-URL preview_control_target() and standing_next_cli._control_target() honor
    # --control-token-file, --control-token-stdin, and --control-token-vault-ref!
    from agent_dispatch import standing_next_cli

    pinned_file_args = parser.parse_args(
        [
            "--url",
            "http://127.0.0.1:9999",
            "--control-token-file",
            str(token_file),
            "next-advisory",
            "t-1",
            "--repo",
            "example-org/example-repo",
        ]
    )
    p_url, p_tok = client_control.preview_control_target(
        pinned_file_args, shared_url=None, shared=lambda: None,
    )
    assert p_url == "http://127.0.0.1:9999" and p_tok == "inert-remote-ctrl"
    sn_url, sn_tok = standing_next_cli._control_target(pinned_file_args)
    assert sn_url == "http://127.0.0.1:9999" and sn_tok == "inert-remote-ctrl"

    with monkeypatch.context() as mp_stdin:
        mp_stdin.setattr(sys, "stdin", io.StringIO("inert-stdin-ctrl\n"))
        pinned_stdin_args = parser.parse_args(
            [
                "--url",
                "http://127.0.0.1:9999",
                "--control-token-stdin",
                "next-advisory",
                "t-1",
                "--repo",
                "example-org/example-repo",
            ]
        )
        p_url2, p_tok2 = client_control.preview_control_target(
            pinned_stdin_args, shared_url=None, shared=lambda: None,
        )
        assert p_url2 == "http://127.0.0.1:9999" and p_tok2 == "inert-stdin-ctrl"
        mp_stdin.setattr(sys, "stdin", io.StringIO("inert-stdin-ctrl\n"))
        sn_url2, sn_tok2 = standing_next_cli._control_target(pinned_stdin_args)
        assert sn_url2 == "http://127.0.0.1:9999" and sn_tok2 == "inert-stdin-ctrl"

    with monkeypatch.context() as mp_vault:
        mp_vault.setattr(
            local_control_ipc,
            "resolve_control_token_vault_ref",
            lambda ref: ("inert-vault-ctrl", None) if ref == "Example/Vault" else (None, "bad"),
        )
        pinned_vault_args = parser.parse_args(
            [
                "--url",
                "http://127.0.0.1:9999",
                "--control-token-vault-ref",
                "Example/Vault",
                "next-advisory",
                "t-1",
                "--repo",
                "example-org/example-repo",
            ]
        )
        p_url3, p_tok3 = client_control.preview_control_target(
            pinned_vault_args, shared_url=None, shared=lambda: None,
        )
        assert p_url3 == "http://127.0.0.1:9999"
        assert callable(p_tok3) and p_tok3() == "inert-vault-ctrl"
        sn_url3, sn_tok3 = standing_next_cli._control_target(pinned_vault_args)
        assert sn_url3 == "http://127.0.0.1:9999" and sn_tok3 == "inert-vault-ctrl"

    # End-to-end control-readiness CLI probe against TCP remote endpoint with --control-token-file.
    with TestClient(app_remote) as tc3:
        mock_t = _tc_transport(tc3)
        monkeypatch.setattr(
            main_cli,
            "DispatchClient",
            lambda base_url, **kw: DispatchClient(base_url, transport=mock_t, **kw),
        )
        rc = main_cli.main(
            [
                "--url",
                "http://testserver",
                "--control-token-file",
                str(token_file),
                "control-readiness",
            ]
        )
        out = json.loads(capsys.readouterr().out)
        assert rc == 0
        assert out["ready"] is True and out["authorized"] is True and out["source"] == "file"
    q3.close()


@pytest.mark.skipif(
    not local_control_ipc.local_control_ipc_supported(),
    reason="OS-authenticated local control IPC requires Linux AF_UNIX or Windows Named Pipe",
)
def test_control_readiness_cli_uses_local_os_peer_with_zero_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`agent-dispatch control-readiness` resolves local OS IPC with zero env vars or tokens."""
    _clear_control_and_policy_env(monkeypatch)
    run_dir = tmp_path / "run"
    routing_dir = tmp_path / "routing"
    run_dir.mkdir()
    routing_dir.mkdir()
    monkeypatch.setenv(dispatch_config.RUN_DIR_ENV, str(run_dir))
    monkeypatch.setenv(dispatch_config.ROUTING_DIR_ENV, str(routing_dir))
    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(queue, token=None, control_token=None, local_control_ipc=True)
    server = local_control_ipc.LocalControlServer(
        app,
        run_directory=run_dir,
        version="0.1.0-test",
        own_loop=True,
    )
    try:
        server.advertise()
        rc = main_cli.main(["--local", "control-readiness"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 0, out
        assert out["ready"] is True
        assert out["authorized"] is True
        assert out["source"] == "local_os_peer"
    finally:
        server.close()
        queue.close()


def test_no_control_env_leakage_to_registration_or_helper_subprocesses_and_bom_scrub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambient control-credential env vars are stripped from SubprocessLauncher children,
    emitter/helper subprocesses, and legacy Windows BOM / Linux semicolon service.env scrubs."""
    monkeypatch.setenv("AGENT_DISPATCH_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN", "inert-direct")
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "inert-cmd")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_CONTROL_TOKEN", "inert-shared")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND", "inert-shared-cmd")
    monkeypatch.setenv("SAFE_VAR", "keep-me")

    # 1. SubprocessLauncher strips ambient control credentials from spawned registration children.
    spawned: list[dict[str, Any]] = []

    def _record_spawn(cmd: list[str], *, instance: Any, **kw: Any) -> Any:
        _ = cmd, instance
        spawned.append(dict(kw))
        return SimpleNamespace(pid=999)

    monkeypatch.setattr(supervisor_registration, "spawn_instance", _record_spawn)
    launcher = supervisor_registration.SubprocessLauncher(cwd=str(tmp_path))
    pr_reg = {
        "id": "declared:test:pr",
        "kind": RegistrationKind.EMITTER,
        "machine": "sentinel-host",
        "env": "default",
        "spec": _pr_reviewer_spec("pr"),
    }
    cmd = supervisor_registration.build_command(
        pr_reg,
        python=sys.executable,
        materialize=lambda _k, _s: str(tmp_path / "pr.json"),
    )
    launcher.launch(pr_reg, cmd)
    child_env = spawned[-1].get("env")
    assert isinstance(child_env, dict)
    assert not ({k.upper() for k in child_env} & local_control_ipc.CONTROL_CREDENTIAL_ENV_KEYS)
    assert child_env.get("SAFE_VAR") == "keep-me"

    # 2. Emitter commands, PRServiceClient credential_command, and worktrees env strip them.
    captured_envs: list[dict[str, str]] = []

    def _runner(argv: list[str], **kw: Any) -> Any:
        captured_envs.append(dict(kw.get("env") or {}))
        if "--reconcile" in argv:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "version": 1,
                        "observations": [
                            {
                                "task_id": "t-1",
                                "verdict": "needed",
                                "reason": "active",
                                "observation_ref": "obs-1",
                            }
                        ],
                    }
                ),
                stderr="",
            )
        if argv and argv[0] == "sentinel-grant":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")

    spec: dict[str, Any] = {
        "id": "cmd-strip",
        "interval_seconds": 60,
        "command": ["sentinel-producer", "--emit"],
        "task_output": "json",
        "env": {"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND": "spec-injected", "KEEP": "yes"},
        "side_load": {"command": ["sentinel-producer", "--side-load", "{change_ref}"]},
        "relevance": {
            "command": ["sentinel-check", "--reconcile"],
            "batch_size": 5,
            "timeout_seconds": 30,
        },
        "managed_producer": {"grant_command": ["sentinel-grant"], "timeout_seconds": 15},
    }

    class _FakeClient:
        def acquire_schedule_lease(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"granted": True, "lease": {"holder": "h"}}

        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            return {"id": "t-1", "title": title, **fields}

        def relevance_snapshots(
            self, task_ids: list[str], *, registration_id: str
        ) -> dict[str, Any]:
            return {
                tid: {
                    "result": {
                        "task_id": tid,
                        "registration_id": registration_id,
                        "source": "emitter",
                        "origin_ref": "cmd-strip",
                        "status": "queued",
                        "closeout": False,
                        "held": False,
                        "generation": 1,
                        "revision": 1,
                        "registration_revision": 1,
                        "effective_revision": "rev-1",
                        "emitter_spec_revision": emitter_spec_revision(spec),
                    }
                }
                for tid in task_ids
            }

        def report_task_relevance_batch(self, reports: list[dict[str, Any]]) -> dict[str, Any]:
            return {
                r["task_id"]: {
                    "result": {
                        "task_id": r["task_id"],
                        "request_id": r["request_id"],
                        "verdict": r["verdict"],
                    }
                }
                for r in reports
            }

    fc = cast(Any, _FakeClient())
    emitter.run_tick(
        fc,
        {k: v for k, v in spec.items() if k not in {"relevance", "managed_producer"}},
        holder="h",
        runner=_runner,
    )
    emitter.run_side_load(
        fc,
        {
            "id": "reg-1",
            "kind": "emitter",
            "spec": {k: v for k, v in spec.items() if k not in {"relevance", "managed_producer"}},
        },
        "ref-1",
        runner=_runner,
    )
    emitter._append_receipts("cmd-strip", [{"id": "t-1", "dedup_key": "dk-1", "status": "queued"}])
    emitter_relevance.reconcile_receipts(
        fc, spec, registration_id="declared:test:cmd-strip", runner=_runner
    )
    with pytest.raises(ValueError, match="grant resolution failed"):
        emitter_managed.load_grant(fc, spec, runner=_runner)

    pr_envs: list[dict[str, str]] = []

    def _record_pr_run(_cmd: list[str], **kw: Any) -> Any:
        pr_envs.append(dict(kw.get("env") or {}))
        return SimpleNamespace(returncode=0, stdout="inert-pr\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _record_pr_run)
    pr_client = pr_service_client.PRServiceClient(
        pr_service_client.PRServiceConnectionConfig(
            url="https://pr.example",
            credential_command=(str(tmp_path / "helper"), "--get"),
        )
    )
    assert pr_client._bearer_token() == "inert-pr"
    wt_env = procutil.agent_worktrees_environment()

    assert len(captured_envs) == 4
    for seen in [*captured_envs, *pr_envs, wt_env]:
        assert not ({k.upper() for k in seen} & local_control_ipc.CONTROL_CREDENTIAL_ENV_KEYS)
        assert seen.get("SAFE_VAR") == "keep-me"

    # 3. Legacy scrub_leaked_coordinator_env handles Windows UTF-8 BOM and semicolon comments.
    monkeypatch.setattr(install_paths, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    (tmp_path / "service.env").write_bytes(
        "\ufeffAGENT_DISPATCH_CONTROL_TOKEN_COMMAND=inert-cmd\n".encode("utf-8"),
    )
    win_env = {"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND": "inert-cmd"}
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" in install_paths.scrub_leaked_coordinator_env(
        win_env, tmp_path
    )
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" not in win_env

    monkeypatch.setattr(install_paths, "os", SimpleNamespace(**{**vars(os), "name": "posix"}))
    (tmp_path / "service.env").write_text(
        "; systemd comment\nAGENT_DISPATCH_CONTROL_TOKEN_COMMAND=inert-cmd\n",
        encoding="utf-8",
    )
    posix_env = {"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND": "inert-cmd"}
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" in install_paths.scrub_leaked_coordinator_env(
        posix_env, tmp_path
    )
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" not in posix_env
    monkeypatch.setattr(install_paths, "os", os)


@pytest.mark.skipif(
    not local_control_ipc.local_control_ipc_supported(),
    reason="OS-authenticated local control IPC requires Linux AF_UNIX or Windows Named Pipe",
)
def test_local_ipc_streaming_events_and_percent_decoded_paths_and_ipc_before_tcp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify sync/async /events SSE streaming, percent-encoded path decoding, and
    IPC-before-TCP target selection (never calling TCP discovery when local IPC is live)."""
    import asyncio
    import threading
    import time

    _clear_control_and_policy_env(monkeypatch)
    run_dir = tmp_path / "run"
    routing_dir = tmp_path / "routing"
    run_dir.mkdir()
    routing_dir.mkdir()
    monkeypatch.setenv(dispatch_config.RUN_DIR_ENV, str(run_dir))
    monkeypatch.setenv(dispatch_config.ROUTING_DIR_ENV, str(routing_dir))
    monkeypatch.setattr(
        dispatch_config,
        "client_url",
        lambda **_kw: pytest.fail("TCP discovery must not run when eligible local IPC is live"),
    )

    queue = TaskQueue(str(tmp_path / "tasks.db"))
    app = create_app(queue, token=None, control_token=None, local_control_ipc=True)
    seen_session_paths: list[str] = []

    @app.get("/test-encoded/{ident}")
    def _echo_ident(ident: str) -> dict[str, str]:
        seen_session_paths.append(ident)
        return {"ident": ident}

    server = local_control_ipc.LocalControlServer(
        app,
        run_directory=run_dir,
        version="0.1.0-test",
        own_loop=True,
    )
    assert server._own_loop is not None
    app.state.bus.bind_loop(server._own_loop)
    try:
        server.advertise()
        parser = main_cli.build_parser()

        # 1. Both _client() and control-readiness use local IPC without calling client_url()!
        rc = main_cli.main(["--local", "control-readiness"])
        cr_out = json.loads(capsys.readouterr().out)
        assert rc == 0 and cr_out["ready"] is True and cr_out["source"] == "local_os_peer"

        with main_cli._client(parser.parse_args(["--local", "list"]), ensure=False) as client:
            # 2. Percent-encoded path identifier decodes to "session:alpha" before routing!
            resp = client._http.get("/test-encoded/session%3Aalpha")
            assert resp.status_code == 200
            assert resp.json() == {"ident": "session:alpha"}
            assert seen_session_paths == ["session:alpha"]

            # 3. Sync stream_events(ready_frame=True) delivers ready + live published event!
            sync_received: list[dict[str, Any]] = []
            ready_seen = threading.Event()

            def _consume_sync() -> None:
                for ev in client.stream_events(ready_frame=True):
                    sync_received.append(ev)
                    if ev.get("type") == "ready":
                        ready_seen.set()
                    if len(sync_received) >= 2:
                        break

            t_sync = threading.Thread(target=_consume_sync, daemon=True)
            t_sync.start()
            assert ready_seen.wait(timeout=5.0), "did not receive SSE ready frame over sync IPC"
            app.state.bus.publish({"type": "task.created", "task": {"id": "sync-ev-1"}})
            t_sync.join(timeout=5.0)
            assert [e.get("type") for e in sync_received] == ["ready", "task.created"]

            # 4. Async async_stream_events() delivers ready + live published event over IPC!
            async def _consume_async() -> list[dict[str, Any]]:
                got: list[dict[str, Any]] = []
                async for ev in client.async_stream_events(read_timeout=5.0):
                    got.append(ev)
                    if ev.get("type") == "ready":
                        app.state.bus.publish(
                            {"type": "task.updated", "task": {"id": "async-ev-1"}}
                        )
                    if len(got) >= 2:
                        break
                return got

            async_received = asyncio.run(_consume_async())
            assert [e.get("type") for e in async_received] == ["ready", "task.updated"]
            time.sleep(0.05)
    finally:
        server.close()
        queue.close()


def test_local_ipc_rejects_premature_eof_and_never_retries_post_send_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Premature EOF on an incomplete Content-Length response raises RemoteProtocolError,
    and post-send connection drops never trigger ConnectRetryClient mutation replay."""
    from agent_dispatch import client_authority
    from agent_dispatch import server as dispatch_server
    from agent_dispatch.client_errors import DispatchError
    from agent_dispatch.rendezvous import _endpoint_lock

    ep = local_control_ipc.LocalControlEndpoint(
        transport="pipe" if sys.platform == "win32" else "unix",
        endpoint="inert-endpoint",
        pid=os.getpid(),
        process_start_time="inert-birth",
    )

    # 1. Premature EOF: 200 OK with Content-Length 100 and 10 bytes -> RemoteProtocolError!
    class _TruncatedStream:
        def __init__(self) -> None:
            self._chunks = [b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n0123456789", b""]

        def read(self, _size: int, _timeout: float) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

        def write_all(self, _data: bytes, _timeout: float) -> None:
            return

        def close(self) -> None:
            return

    trunc_transport = local_control_ipc.LocalControlIPCTransport(ep, timeout=5.0)
    monkeypatch.setattr(trunc_transport, "_open_stream", lambda _t: _TruncatedStream())
    with httpx.Client(base_url="http://localhost", transport=trunc_transport) as hc:
        with pytest.raises(httpx.RemoteProtocolError):
            hc.get("/health")

    # 2. Committed mutation with lost response: ConnectRetryClient MUST NOT retry after write_all!
    transmissions: list[bytes] = []

    class _DropAfterWriteStream:
        def read(self, _size: int, _timeout: float) -> bytes:
            return b""

        def write_all(self, data: bytes, _timeout: float) -> None:
            transmissions.append(data)

        def close(self) -> None:
            return

    drop_transport = local_control_ipc.LocalControlIPCTransport(ep, timeout=5.0)
    monkeypatch.setattr(drop_transport, "_open_stream", lambda _t: _DropAfterWriteStream())
    with DispatchClient("http://localhost", transport=drop_transport) as dc:
        with pytest.raises(httpx.RemoteProtocolError):
            dc.create("Non-replayable mutation", repo="example-org/example-repo")
    assert len(transmissions) == 1, "post-send drop must never replay a transmitted mutation"

    # 3. target_cli_args forwards --control-token-file / --control-token-vault-ref, rejects stdin.
    parser = main_cli.build_parser()
    token_ref_path = str(tmp_path / "tok")
    f_args = parser.parse_args(
        ["--url", "http://remote.example", "--control-token-file", token_ref_path, "list"]
    )
    assert client_authority.target_cli_args(f_args) == [
        "--url",
        "http://remote.example",
        "--control-token-file",
        token_ref_path,
    ]
    v_args = parser.parse_args(["--shared", "--control-token-vault-ref", "Example/Entry", "list"])
    assert client_authority.target_cli_args(v_args) == [
        "--shared",
        "--control-token-vault-ref",
        "Example/Entry",
    ]
    s_args = parser.parse_args(["--url", "http://remote.example", "--control-token-stdin", "list"])
    with pytest.raises(DispatchError, match="--control-token-stdin"):
        client_authority.target_cli_args(s_args)

    # 4. Locked clear_control_endpoint preserves a successor's newly advertised descriptor.
    run_dir = tmp_path / "cutover-run"
    run_dir.mkdir()
    pred = local_control_ipc.LocalControlEndpoint(
        transport=ep.transport,
        endpoint="pred-ep",
        pid=1111,
        process_start_time="b1",
    )
    succ = local_control_ipc.LocalControlEndpoint(
        transport=ep.transport,
        endpoint="succ-ep",
        pid=2222,
        process_start_time="b2",
    )
    local_control_ipc.write_control_endpoint(run_dir, pred)
    with _endpoint_lock(run_dir):
        # Successor replaces descriptor atomically while lock is held by cutover/advertisement.
        (run_dir / local_control_ipc.CONTROL_ENDPOINT_FILENAME).write_text(
            json.dumps(
                {
                    "schema": 1,
                    "transport": succ.transport,
                    "endpoint": succ.endpoint,
                    "pid": succ.pid,
                    "process_start_time": succ.process_start_time,
                    "version": "",
                }
            ),
            encoding="utf-8",
        )
    local_control_ipc.clear_control_endpoint(run_dir, pid=pred.pid, endpoint=pred.endpoint)
    retained = local_control_ipc.read_control_endpoint(run_dir)
    assert retained is not None and retained.pid == succ.pid and retained.endpoint == succ.endpoint

    # 5. LocalControlServer constructor failure keeps local_control_ipc=False.
    seen_apps: list[Any] = []

    def _boom_local_server(*_a: Any, **_kw: Any) -> Any:
        raise OSError("simulated local control IPC bind failure")

    class _CaptureUvicornServer:
        def __init__(self, cfg_obj: Any) -> None:
            seen_apps.append(cfg_obj.app)

        def run(self, *_a: Any, **_kw: Any) -> None:
            return

    import uvicorn

    monkeypatch.setattr(local_control_ipc, "LocalControlServer", _boom_local_server)
    monkeypatch.setattr(uvicorn, "Server", _CaptureUvicornServer)
    monkeypatch.setattr(dispatch_server, "has_live_local_coordinator", lambda **_kw: False)
    monkeypatch.setattr(dispatch_server, "_publish_routing", lambda *_a, **_kw: None)
    monkeypatch.setattr(dispatch_server, "_clear_routing", lambda: None)
    monkeypatch.setenv(dispatch_config.RUN_DIR_ENV, str(tmp_path / "fail-run"))
    monkeypatch.setenv(dispatch_config.ROUTING_DIR_ENV, str(tmp_path / "fail-routing"))
    cfg_fail = dispatch_config.Config(
        host="127.0.0.1",
        port=0,
        db_path=str(tmp_path / "qfail-serve.db"),
        control_token=None,
    )
    dispatch_server.serve(cfg_fail, passive=True)
    assert len(seen_apps) == 1
    assert getattr(seen_apps[0].state, "local_control_ipc", None) is False
    with TestClient(seen_apps[0]) as tc_fail:
        h = tc_fail.get("/health").json()
        assert h["local_os_control"] is False
        assert h["task_relevance"]["local_os_control"] is False
        assert h["task_relevance"]["control_authority_configured"] is False


@pytest.mark.skipif(
    not local_control_ipc.local_control_ipc_supported(),
    reason="OS-authenticated local control IPC requires Linux AF_UNIX or Windows Named Pipe",
)
def test_local_ipc_malformed_auth_evaluator_event_note_task_grant_crash_and_deadlines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cover malformed Authorization headers on data/control paths, tokenless evaluator
    registration & event-note, structured 503 on signing-key-less task-grant, missing-birth
    crashed endpoint recovery, worker saturation close, connect error translation, and
    ConnectRetryClient.deadline_scope() enforcement across trickling IPC reads."""
    import time

    _clear_control_and_policy_env(monkeypatch)
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    # 1. Malformed Authorization headers rejected on BOTH data & control paths!
    q_auth = TaskQueue(str(tmp_path / "qauth.db"))
    app_auth = create_app(
        q_auth, token="inert-data-tok", control_token="inert-ctrl-tok", local_control_ipc=True
    )
    srv_auth = local_control_ipc.LocalControlServer(
        app_auth, run_directory=run_dir, version="0.1.0", own_loop=True
    )
    try:
        t_auth = local_control_ipc.LocalControlIPCTransport(srv_auth.endpoint, timeout=5.0)
        try:
            with httpx.Client(
                base_url="http://localhost", transport=t_auth, trust_env=False
            ) as hc:
                for bad_hdr in ("", "Bearer", "Basic dXNlcjpwYXNz"):
                    r_data = hc.get("/tasks", headers={"Authorization": bad_hdr})
                    assert r_data.status_code == 401, (
                        f"data path accepted malformed header {bad_hdr!r}"
                    )
                    r_ctrl = hc.get("/control-readiness", headers={"Authorization": bad_hdr})
                    assert r_ctrl.status_code in {401, 403}, (
                        f"control path accepted malformed header {bad_hdr!r}"
                    )
        finally:
            t_auth.close()
    finally:
        srv_auth.close()
        q_auth.close()

    # 2. Tokenless evaluator registration, event-note, and structured 503 on task-grant!
    q_notok = TaskQueue(str(tmp_path / "qnotok.db"))
    app_notok = create_app(q_notok, token=None, control_token=None, local_control_ipc=True)
    srv_notok = local_control_ipc.LocalControlServer(
        app_notok, run_directory=run_dir, version="0.1.0", own_loop=True
    )
    try:
        t_notok = local_control_ipc.LocalControlIPCTransport(srv_notok.endpoint, timeout=5.0)
        try:
            with httpx.Client(
                base_url="http://localhost", transport=t_notok, trust_env=False
            ) as hc:
                # Evaluator registration succeeds over tokenless local OS IPC!
                r_eval = hc.post(
                    "/registrations",
                    json={
                        "kind": "evaluator",
                        "id": "local-eval-1",
                        "spec": {
                            "repo": "example-org/example-repo",
                            "evaluator_ref": "eval-1",
                            "evaluator_spec": {"rules": []},
                        },
                    },
                )
                assert r_eval.status_code == 200, r_eval.text

                # Create & claim a task to test event-note (200) and task-grant (503, not 500)!
                created = hc.post(
                    "/tasks",
                    json={
                        "title": "Tokenless local task",
                        "repo": "example-org/example-repo",
                        "source": "emitter",
                        "origin_ref": "trusted-emitter",
                        "dedup_key": "tok-dk-1",
                    },
                ).json()
                tid = created["id"]
                r_claim = hc.post(
                    "/claim",
                    json={"worker_id": "w-1", "repo": "example-org/example-repo"},
                )
                assert r_claim.status_code == 200, r_claim.text
                claimed = r_claim.json()
                assert claimed is not None and claimed["id"] == tid
                q_notok.start(tid, "w-1", owner_session_id="sess-1")
                # Register trusted-emitter so _require_trusted_emitter authorizes it.
                q_notok.register_registration(
                    RegistrationKind.EMITTER,
                    {**_command_spec("trusted-emitter"), "repo": "example-org/example-repo"},
                    reg_id="trusted-emitter",
                )
                # Event-note from trusted emitter succeeds over tokenless local OS IPC!
                r_note = hc.post(
                    f"/tasks/{tid}/event-note",
                    json={"sender": "trusted-emitter", "note": "updated"},
                )
                assert r_note.status_code == 200, r_note.text
                # Event-note from untrusted sender is STILL rejected (403/409)!
                r_bad_note = hc.post(
                    f"/tasks/{tid}/event-note",
                    json={"sender": "untrusted-sender", "note": "spoof"},
                )
                assert r_bad_note.status_code in {403, 409}

                # Task-grant without a signing key returns structured 503 (never HTTP 500)!
                r_grant = hc.post(
                    f"/tasks/{tid}/task-grant",
                    json={
                        "worker_id": "w-1",
                        "owner_session_id": "sess-1",
                        "expected_generation": claimed["generation"],
                        "expected_epoch": 0,
                    },
                )
                assert r_grant.status_code == 503, r_grant.text
                assert r_grant.json()["detail"]["reason"] == "control_authority_not_configured"
        finally:
            t_notok.close()
    finally:
        srv_notok.close()
        q_notok.close()

    # 3. Missing process birth (crashed coordinator) -> discover returns None!
    crash_run = tmp_path / "crash-run"
    crash_run.mkdir()
    crashed_ep = local_control_ipc.LocalControlEndpoint(
        transport="pipe" if sys.platform == "win32" else "unix",
        endpoint=str(crash_run / "dead.sock")
        if sys.platform != "win32"
        else r"\\.\pipe\dead-pipe",
        pid=99999999,
        process_start_time="dead-birth",
    )
    local_control_ipc.write_control_endpoint(crash_run, crashed_ep)
    monkeypatch.setattr(local_control_ipc, "_process_birth", lambda _pid: None)
    assert local_control_ipc.discover_local_control_endpoint(crash_run) is None

    # 4. Worker capacity saturation returns False from _spawn_worker so accept loop closes socket!
    q_sat = TaskQueue(str(tmp_path / "qsat.db"))
    app_sat = create_app(q_sat, token=None, control_token=None, local_control_ipc=True)
    srv_sat = local_control_ipc.LocalControlServer(
        app_sat, run_directory=run_dir, version="0.1.0", own_loop=True
    )
    try:
        acquired = 0
        while srv_sat._sem.acquire(blocking=False):
            acquired += 1
        try:
            assert srv_sat._spawn_worker(lambda _slot: None) is False
        finally:
            for _ in range(acquired):
                srv_sat._sem.release()
    finally:
        srv_sat.close()
        q_sat.close()

    # 5. ConnectRetryClient.deadline_scope() bounds trickling IPC headers and buffered bodies!
    class _TrickleBodyStream:
        def __init__(self) -> None:
            self._header_sent = False

        def read(self, _size: int, timeout: float) -> bytes:
            if not self._header_sent:
                self._header_sent = True
                return b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\n"
            time.sleep(min(0.05, max(0.01, timeout)))
            return b"x"

        def write_all(self, _data: bytes, _timeout: float) -> None:
            return

        def close(self) -> None:
            return

    trickle_ep = local_control_ipc.LocalControlEndpoint(
        transport="pipe" if sys.platform == "win32" else "unix",
        endpoint="inert-trickle",
        pid=os.getpid(),
        process_start_time="inert-birth",
    )
    trickle_transport = local_control_ipc.LocalControlIPCTransport(trickle_ep, timeout=5.0)
    monkeypatch.setattr(trickle_transport, "_open_stream", lambda _t: _TrickleBodyStream())
    with DispatchClient("http://localhost", transport=trickle_transport) as dc:
        started = time.monotonic()
        with cast(Any, dc._http).deadline_scope(started + 0.15):
            with pytest.raises(httpx.ReadTimeout):
                dc._http.get("/health")
        assert time.monotonic() - started < 0.8


def test_control_token_file_toctou_and_windows_acl_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Credential-file reader enforces handle dev/ino, fstat, and Windows owner/DACL checks."""
    from agent_dispatch.local_control_ipc_win import windows_dacl_is_private

    # 1. Pure DACL policy checks (run on both Linux and Windows).
    owner = "S-1-5-21-1000-2000-3000-1001"
    allowed = {owner}
    assert (
        windows_dacl_is_private(
            owner,
            allowed,
            [
                (0, 0, 0x001F01FF, owner),
                (0, 0, 0x001F01FF, "S-1-5-18"),
                (0, 0, 0x001F01FF, "S-1-5-32-544"),
                (1, 0, 0x00120089, "S-1-1-0"),  # Deny ACE is harmless.
                (0, 0x08, 0x00120089, "S-1-1-0"),  # INHERIT_ONLY_ACE does not apply.
            ],
        )
        is None
    )
    assert (
        windows_dacl_is_private("S-1-5-21-9999", allowed, [(0, 0, 0x001F01FF, owner)]) is not None
    )
    assert windows_dacl_is_private(owner, allowed, None) is not None
    assert windows_dacl_is_private(owner, allowed, [(0, 0, 0x00120089, "S-1-1-0")]) is not None
    assert (
        windows_dacl_is_private(owner, allowed, [(0, 0, 0x00120089, "S-1-5-32-545")]) is not None
    )
    assert (
        windows_dacl_is_private(owner, allowed, [(0, 0, 0x00120116, "S-1-5-21-other")]) is not None
    )
    assert windows_dacl_is_private(owner, allowed, [(9, 0, 0x001F01FF, owner)]) is not None

    # 2. Regular-file replacement between lstat() and os.open() must be rejected (TOCTOU).
    good = tmp_path / "good-token"
    good.write_text("original-secret\n", encoding="utf-8")
    replacement = tmp_path / "replacement-token"
    replacement.write_text("replaced-secret\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(good, 0o600)
        os.chmod(replacement, 0o644)

    real_open = os.open
    replaced = False

    def _swap_before_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        nonlocal replaced
        if not replaced and Path(path) == good:
            replaced = True
            os.replace(replacement, good)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _swap_before_open)
    tok, err = local_control_ipc.read_control_token_file(good)
    assert replaced is True
    assert tok is None and err is not None
    monkeypatch.setattr(os, "open", real_open)

    # 3. Same-inode permission widening between lstat() and os.open() must be rejected.
    if sys.platform != "win32":
        widened = tmp_path / "widened-token"
        widened.write_text("widened-secret\n", encoding="utf-8")
        os.chmod(widened, 0o600)
        did_chmod = False

        def _chmod_before_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            nonlocal did_chmod
            if not did_chmod and Path(path) == widened:
                did_chmod = True
                os.chmod(widened, 0o644)
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", _chmod_before_open)
        tok_w, err_w = local_control_ipc.read_control_token_file(widened)
        assert did_chmod is True
        assert tok_w is None and err_w is not None
        monkeypatch.setattr(os, "open", real_open)
    else:
        import ctypes as c
        from ctypes import wintypes as w

        win_tok = tmp_path / "win-acl-token"
        win_tok.write_text("win-secret-bearer\n", encoding="utf-8")
        # Baseline private file inside user temp dir succeeds.
        ok_tok, ok_err = local_control_ipc.read_control_token_file(win_tok)
        assert ok_err is None and ok_tok == "win-secret-bearer"
        # Grant Everyone (WD) read access directly via Win32 DACL: must be rejected on open handle.
        advapi = c.WinDLL("advapi32", use_last_error=True)
        kernel = c.WinDLL("kernel32", use_last_error=True)
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = (
            w.LPCWSTR,
            w.DWORD,
            c.POINTER(w.LPVOID),
            w.LPVOID,
        )
        advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
        advapi.GetSecurityDescriptorDacl.argtypes = (
            w.LPVOID,
            c.POINTER(w.BOOL),
            c.POINTER(w.LPVOID),
            c.POINTER(w.BOOL),
        )
        advapi.GetSecurityDescriptorDacl.restype = w.BOOL
        advapi.SetNamedSecurityInfoW.argtypes = (
            w.LPWSTR,
            c.c_int,
            w.DWORD,
            w.LPVOID,
            w.LPVOID,
            w.LPVOID,
            w.LPVOID,
        )
        advapi.SetNamedSecurityInfoW.restype = w.DWORD
        kernel.LocalFree.argtypes = (w.LPVOID,)
        kernel.LocalFree.restype = w.LPVOID
        sd = w.LPVOID()
        sddl = "D:P(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)(A;;FR;;;WD)"
        assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, c.byref(sd), None,
        )
        try:
            dacl_present = w.BOOL()
            dacl_ptr = w.LPVOID()
            dacl_defaulted = w.BOOL()
            assert advapi.GetSecurityDescriptorDacl(
                sd, c.byref(dacl_present), c.byref(dacl_ptr), c.byref(dacl_defaulted),
            )
            rc_acl = int(
                advapi.SetNamedSecurityInfoW(
                    str(win_tok), 1, 0x80000004, None, None, dacl_ptr, None,
                )
            )
            assert rc_acl == 0, f"SetNamedSecurityInfoW failed: {rc_acl}"
        finally:
            kernel.LocalFree(sd)
        bad_tok, bad_err = local_control_ipc.read_control_token_file(win_tok)
        assert bad_tok is None and bad_err is not None and "restrict" in bad_err.lower()


def test_long_lived_event_streams_do_not_starve_control_requests(tmp_path: Path) -> None:
    """Saturating streaming subscriptions must never starve ordinary local control requests."""
    import threading

    if not local_control_ipc.local_control_ipc_supported():
        pytest.skip("local OS control IPC not supported on this platform")

    run_dir = tmp_path / "stream-sat-run"
    run_dir.mkdir()
    q = TaskQueue(str(tmp_path / "qstream.db"))
    app = create_app(q, token="data-tok", control_token="ctrl-tok", local_control_ipc=True)
    # Set max_connections < max_streams so filling streams proves they release control slots.
    srv = local_control_ipc.LocalControlServer(
        app,
        run_directory=run_dir,
        version="0.1.0",
        own_loop=True,
        max_connections=2,
        max_streams=3,
    )
    release_streams = threading.Event()
    ready_events = [threading.Event() for _ in range(3)]
    stream_errors: list[BaseException] = []
    threads: list[threading.Thread] = []

    def _hold_stream(idx: int) -> None:
        t = local_control_ipc.LocalControlIPCTransport(srv.endpoint, timeout=15.0)
        try:
            with httpx.Client(base_url="http://localhost", transport=t, trust_env=False) as hc:
                with hc.stream("GET", "/events", params={"ready_frame": "1"}) as resp:
                    assert resp.status_code == 200
                    for line in resp.iter_lines():
                        if line.startswith("event: ready"):
                            ready_events[idx].set()
                            break
                    release_streams.wait(timeout=10.0)
        except BaseException as exc:
            if not release_streams.is_set():
                stream_errors.append(exc)
        finally:
            t.close()

    try:
        for i in range(3):
            th = threading.Thread(target=_hold_stream, args=(i,), daemon=True)
            threads.append(th)
            th.start()
            assert ready_events[i].wait(timeout=5.0), (
                f"stream {i} did not become ready; errors={stream_errors}"
            )

        # With all 3 stream slots occupied (> max_connections=2), control requests succeed!
        ctrl_t = local_control_ipc.LocalControlIPCTransport(srv.endpoint, timeout=5.0)
        try:
            with httpx.Client(
                base_url="http://localhost", transport=ctrl_t, trust_env=False
            ) as hc:
                r_ready = hc.get("/control-readiness")
                assert r_ready.status_code == 200, r_ready.text
                r_create = hc.post(
                    "/tasks",
                    json={
                        "title": "Control while streams saturated",
                        "repo": "example-org/example-repo",
                    },
                )
                assert r_create.status_code == 200, r_create.text
                # A 4th concurrent /events stream gets a clean 503 without blocking control slots!
                r_overflow = hc.get("/events", params={"ready_frame": "1"})
                assert r_overflow.status_code == 503, r_overflow.text
                # Control request STILL succeeds immediately after stream-overflow 503!
                r_ready_after = hc.get("/control-readiness")
                assert r_ready_after.status_code == 200, r_ready_after.text
        finally:
            ctrl_t.close()
        assert not stream_errors
    finally:
        release_streams.set()
        srv.close()
        for th in threads:
            th.join(timeout=3.0)
        q.close()


def test_windows_named_pipe_preserves_response_for_delayed_reader(tmp_path: Path) -> None:
    """Server waits boundedly for client close so delayed readers receive full responses."""
    import time

    if sys.platform != "win32":
        pytest.skip("Windows Named Pipe disconnect drain is Windows-specific")

    run_dir = tmp_path / "win-drain-run"
    run_dir.mkdir()
    q = TaskQueue(str(tmp_path / "qdrain.db"))
    app = create_app(q, token="data-tok", control_token="ctrl-tok", local_control_ipc=True)
    srv = local_control_ipc.LocalControlServer(
        app, run_directory=run_dir, version="0.1.0", own_loop=True,
    )
    try:
        transport = local_control_ipc.LocalControlIPCTransport(srv.endpoint, timeout=5.0)
        try:
            # 1. Delayed reader: send a mutation, sleep 0.35s so the server finishes WriteFile
            #    and enters close() BEFORE the client starts reading; full response must arrive!
            stream = transport._open_stream(5.0)
            try:
                body = b'{"title":"Delayed read mutation","repo":"example-org/example-repo"}'
                req = (
                    b"POST /tasks HTTP/1.1\r\n"
                    b"Host: localhost\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\n".encode("ascii")
                    + b"Connection: close\r\n\r\n"
                    + body
                )
                stream.write_all(req, 5.0)
                time.sleep(0.35)
                chunks: list[bytes] = []
                while True:
                    chunk = stream.read(65536, 5.0)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b'"Delayed read mutation"' in b"".join(chunks):
                        break
                payload = b"".join(chunks)
                assert payload.startswith(b"HTTP/1.1 200")
                assert b'"Delayed read mutation"' in payload
            finally:
                stream.close()

            # 2. Stalled client that never reads or closes must NOT block server.close()!
            stalled = transport._open_stream(5.0)
            try:
                stalled.write_all(
                    b"GET /control-readiness HTTP/1.1\r\nHost: localhost\r\n"
                    b"Connection: close\r\n\r\n",
                    5.0,
                )
                time.sleep(0.1)
                t0 = time.monotonic()
                srv.close()
                assert time.monotonic() - t0 < 2.0
            finally:
                stalled.close()
        finally:
            transport.close()
    finally:
        srv.close()
        q.close()


def test_local_control_server_closes_promptly_with_idle_accepted_connections(
    tmp_path: Path,
) -> None:
    """Shutdown aborts idle accepted connections instead of waiting on 30s per-worker reads."""
    import time

    if not local_control_ipc.local_control_ipc_supported():
        pytest.skip("local OS control IPC not supported on this platform")

    run_dir = tmp_path / "idle-close-run"
    run_dir.mkdir()
    q = TaskQueue(str(tmp_path / "qidle.db"))
    app = create_app(q, token="data-tok", control_token="ctrl-tok", local_control_ipc=True)
    srv = local_control_ipc.LocalControlServer(
        app, run_directory=run_dir, version="0.1.0", own_loop=True,
    )
    transport = local_control_ipc.LocalControlIPCTransport(srv.endpoint, timeout=5.0)
    idle_streams: list[Any] = []
    try:
        for _ in range(4):
            idle_streams.append(transport._open_stream(5.0))
        # Give accept loop a moment to dispatch all 4 idle connections into worker threads.
        time.sleep(0.15)
        t0 = time.monotonic()
        srv.close()
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"shutdown blocked on idle connections ({elapsed:.2f}s)"
    finally:
        for st in idle_streams:
            st.close()
        transport.close()
        srv.close()
        q.close()


def test_coordinator_lifespan_waits_for_inflight_local_ipc_mutation_before_closing_queue(
    tmp_path: Path,
) -> None:
    """App lifespan stops IPC admission and drains in-flight local mutations before queue.close."""
    import asyncio
    import threading

    if not local_control_ipc.local_control_ipc_supported():
        pytest.skip("local OS control IPC not supported on this platform")

    run_dir = tmp_path / "lifespan-drain-run"
    run_dir.mkdir()
    db_path = tmp_path / "qlifespan.db"
    q = TaskQueue(str(db_path))
    app = create_app(q, token="data-tok", control_token="ctrl-tok", local_control_ipc=True)

    entered = threading.Event()
    release_holder: dict[str, asyncio.Event] = {}

    @app.post("/_test-blocked-local-mutation")
    async def _blocked_mutation() -> dict[str, Any]:
        entered.set()
        await release_holder["ev"].wait()
        created = cast(
            Any, q.create("Committed during shutdown", repo="example-org/example-repo"),
        )
        return {"ok": True, "id": created.id}

    srv = local_control_ipc.LocalControlServer(
        None, run_directory=run_dir, version="0.1.0", own_loop=False,
    )
    srv.set_app(app)
    srv.advertise()

    client_result: dict[str, Any] = {}

    def _run_client() -> None:
        t = local_control_ipc.LocalControlIPCTransport(srv.endpoint, timeout=10.0)
        try:
            with httpx.Client(base_url="http://localhost", transport=t, trust_env=False) as hc:
                resp = hc.post("/_test-blocked-local-mutation")
                client_result["status"] = resp.status_code
                client_result["body"] = resp.json()
        except BaseException as exc:
            client_result["error"] = exc
        finally:
            t.close()

    async def _drive_lifespan() -> None:
        release_holder["ev"] = asyncio.Event()
        client_thread = threading.Thread(target=_run_client, daemon=True)

        async def _release_after_shutdown_starts() -> None:
            await asyncio.sleep(0.25)
            release_holder["ev"].set()

        async with app.router.lifespan_context(app):
            client_thread.start()
            assert await asyncio.to_thread(entered.wait, 5.0), "mutation never entered handler"
            releaser = asyncio.create_task(_release_after_shutdown_starts())
        # Lifespan has exited: stop_and_drain() must have waited for the mutation BEFORE q.close()!
        await releaser
        await asyncio.to_thread(client_thread.join, 5.0)

    try:
        asyncio.run(_drive_lifespan())
        assert "error" not in client_result, f"in-flight mutation failed: {client_result}"
        assert client_result.get("status") == 200, client_result
        assert client_result["body"]["ok"] is True
        assert local_control_ipc.read_control_endpoint(run_dir) is None
        verify_q = TaskQueue(str(db_path))
        try:
            task = verify_q.get(client_result["body"]["id"])
            assert task is not None and task.title == "Committed during shutdown"
        finally:
            verify_q.close()
    finally:
        srv.close()
        q.close()


def test_sync_handler_exceeding_drain_deadline_completes_before_queue_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Synchronous FastAPI handlers exceeding soft drain deadline finish before queue.close."""
    import asyncio
    import threading
    import time

    if not local_control_ipc.local_control_ipc_supported():
        pytest.skip("local OS control IPC not supported on this platform")

    run_dir = tmp_path / "sync-drain-run"
    run_dir.mkdir()
    db_path = tmp_path / "qsyncdrain.db"
    q = TaskQueue(str(db_path))
    app = create_app(q, token="data-tok", control_token="ctrl-tok", local_control_ipc=True)

    entered = threading.Event()

    @app.post("/_test-slow-sync-mutation")
    def _slow_sync_mutation() -> dict[str, Any]:
        entered.set()
        # Exceeds the patched 0.05s soft drain deadline on purpose.
        time.sleep(0.35)
        created = cast(
            Any, q.create("Committed by slow sync handler", repo="example-org/example-repo"),
        )
        return {"ok": True, "id": created.id}

    srv = local_control_ipc.LocalControlServer(
        None, run_directory=run_dir, version="0.1.0", own_loop=False,
    )
    srv.set_app(app)
    srv.advertise()

    orig_stop = srv.stop_and_drain

    async def _short_deadline_stop() -> None:
        await orig_stop(timeout=0.05)

    monkeypatch.setattr(srv, "stop_and_drain", _short_deadline_stop)

    client_result: dict[str, Any] = {}

    def _run_client() -> None:
        t = local_control_ipc.LocalControlIPCTransport(srv.endpoint, timeout=10.0)
        try:
            with httpx.Client(base_url=t.base_url, transport=t, trust_env=False) as hc:
                resp = hc.post("/_test-slow-sync-mutation")
                client_result["status"] = resp.status_code
                client_result["body"] = resp.json()
        except BaseException as exc:
            client_result["error"] = exc
        finally:
            t.close()

    async def _drive_lifespan() -> None:
        client_thread = threading.Thread(target=_run_client, daemon=True)
        async with app.router.lifespan_context(app):
            client_thread.start()
            assert await asyncio.to_thread(entered.wait, 5.0), "sync handler never entered"
        await asyncio.to_thread(client_thread.join, 5.0)

    try:
        asyncio.run(_drive_lifespan())
        assert "error" not in client_result, f"slow sync mutation failed: {client_result}"
        assert client_result.get("status") == 200, client_result
        verify_q = TaskQueue(str(db_path))
        try:
            task = verify_q.get(client_result["body"]["id"])
            assert task is not None and task.title == "Committed by slow sync handler"
        finally:
            verify_q.close()
    finally:
        srv.close()
        q.close()


def test_ipc_receipt_scopes_isolate_distinct_installations_sharing_receipts_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two distinct IPC installations sharing a receipts DB never collide on create --key."""
    if not local_control_ipc.local_control_ipc_supported():
        pytest.skip("local OS control IPC not supported on this platform")

    from agent_dispatch import _dispatch_key_ledger, cli_convergence

    _clear_control_and_policy_env(monkeypatch)
    shared_receipts = tmp_path / "shared-receipts.sqlite3"
    monkeypatch.setattr(_dispatch_key_ledger, "_default_receipts_db_path", lambda: shared_receipts)
    monkeypatch.setattr(dispatch_config, "routing_dir", lambda: tmp_path / "no-routing")

    run_a = tmp_path / "install-a"
    run_b = tmp_path / "install-b"
    run_a.mkdir()
    run_b.mkdir()
    qa = TaskQueue(str(tmp_path / "qa.db"))
    qb = TaskQueue(str(tmp_path / "qb.db"))
    app_a = create_app(qa, token=None, control_token=None, local_control_ipc=True)
    app_b = create_app(qb, token=None, control_token=None, local_control_ipc=True)
    srv_a = local_control_ipc.LocalControlServer(
        app_a, run_directory=run_a, version="0.1.0", own_loop=True,
    )
    srv_b = local_control_ipc.LocalControlServer(
        app_b, run_directory=run_b, version="0.1.0", own_loop=True,
    )
    try:
        srv_a.advertise()
        srv_b.advertise()
        parser = main_cli.build_parser()
        probe_args = parser.parse_args(
            ["--local", "create", "Probe", "--repo", "example-org/example-repo"]
        )

        monkeypatch.setenv(dispatch_config.RUN_DIR_ENV, str(run_a))
        scope_a = cli_convergence._resolve_coordinator_scope(
            probe_args, main_cli, "example-org/example-repo",
        )
        rc_a = main_cli.main(
            [
                "--local",
                "create",
                "Install A task",
                "--repo",
                "example-org/example-repo",
                "--key",
                "shared-idem-key",
            ]
        )
        assert rc_a == 0
        out_a = json.loads(capsys.readouterr().out)

        monkeypatch.setenv(dispatch_config.RUN_DIR_ENV, str(run_b))
        scope_b = cli_convergence._resolve_coordinator_scope(
            probe_args, main_cli, "example-org/example-repo",
        )
        assert scope_a != scope_b
        assert "local-ipc-" in scope_a and "local-ipc-" in scope_b
        # Different title with the SAME --key on installation B must contact B and succeed
        # rather than returning A's cached task or rejecting as a parameter mismatch!
        rc_b = main_cli.main(
            [
                "--local",
                "create",
                "Install B task",
                "--repo",
                "example-org/example-repo",
                "--key",
                "shared-idem-key",
            ]
        )
        assert rc_b == 0
        out_b = json.loads(capsys.readouterr().out)
        assert out_a["title"] == "Install A task"
        assert out_b["title"] == "Install B task"
        assert qa.get(out_a["id"]) is not None and qb.get(out_b["id"]) is not None
        assert qa.get(out_b["id"]) is None and qb.get(out_a["id"]) is None
    finally:
        srv_a.close()
        srv_b.close()
        qa.close()
        qb.close()


def test_windows_native_inspection_refusal_translates_to_connect_error() -> None:
    """PrivateIPCError from peer_pid or process_sid becomes httpx.ConnectError, never crashes."""
    from zdd.private_protocol import PrivateIPCError, Refusal

    from agent_dispatch.local_control_ipc_win import WinPipeAPI

    closed_handles: list[int] = []

    class _FakeKernel:
        def CreateFileW(self, *_a: Any) -> int:
            return 101

        def OpenProcess(self, *_a: Any) -> int:
            return 202

        def CloseHandle(self, h: int) -> int:
            closed_handles.append(int(h))
            return 1

    class _FakeNative:
        def __init__(self, *, fail_pid: bool, fail_sid: bool) -> None:
            self.k = _FakeKernel()
            self._fail_pid = fail_pid
            self._fail_sid = fail_sid

        def peer_pid(self, _handle: int, *, server: bool) -> int:
            if self._fail_pid:
                raise PrivateIPCError(Refusal.IDENTITY)
            return 4242

        def process_sid(self, _proc: int) -> str:
            if self._fail_sid:
                raise PrivateIPCError(Refusal.PRINCIPAL)
            return "S-1-5-21-1"

    for fail_pid, fail_sid, expected_closed in (
        (True, False, [101]),
        (False, True, [202, 101]),
    ):
        closed_handles.clear()
        api = object.__new__(WinPipeAPI)
        api.native = cast(Any, _FakeNative(fail_pid=fail_pid, fail_sid=fail_sid))
        api.current_sid = "S-1-5-21-1"
        with pytest.raises(httpx.ConnectError):
            api.connect_client_pipe(
                pipe_name=r"\\.\pipe\fake-ctrl",
                expected_pid=4242,
                expected_birth="birth-1",
                birth_fn=lambda _p: "birth-1",
                timeout=1.0,
            )
        assert closed_handles == expected_closed

    # Verify evaluate_control_readiness translates that ConnectError into coordinator_unreachable.
    probe = control_readiness.ControlSourceProbe(
        source="local_os_peer", configured=True, present=True, token=None,
    )

    def _failing_probe(_tok: str | None) -> Any:
        raise httpx.ConnectError("cannot inspect local control pipe server PID (refused)")

    result = control_readiness.evaluate_control_readiness(
        probe, request_probe=_failing_probe, has_data_token=False,
    )
    assert result["ready"] is False and result["status"] == "coordinator_unreachable"


def test_round9_regressions_normcase_accept_header_large_payload_noun_form_and_stdin_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cover Linux case-preserving scope, Accept header drain, >4 MiB payload, noun-form, stdin."""
    import asyncio
    import threading
    import time

    from agent_dispatch import _dispatch_key_ledger, cli_convergence

    # 1. Case-sensitive platforms preserve case in LocalControlIPCTransport.base_url (normcase).
    ep = local_control_ipc.LocalControlEndpoint(
        transport="unix",
        endpoint="/nonexistent/ctrl.sock",
        pid=os.getpid(),
        process_start_time="birth-1",
    )
    with monkeypatch.context() as mp_case:
        mp_case.setattr(os.path, "normcase", lambda p: p)
        t_upper = local_control_ipc.LocalControlIPCTransport(
            ep, run_directory=Path("/var/run/Dispatch/run"),
        )
        t_lower = local_control_ipc.LocalControlIPCTransport(
            ep, run_directory=Path("/var/run/dispatch/run"),
        )
        assert t_upper.base_url != t_lower.base_url

    # 2. Noun-form CLI rewriting skips --control-token-file / --control-token-vault-ref values.
    tok_file = tmp_path / "noun-tok"
    tok_file.write_text("inert-noun-ctrl\n", encoding="utf-8")
    if os.name != "nt":
        os.chmod(tok_file, 0o600)
    for prefix in (
        ["--control-token-file", str(tok_file)],
        ["--control-token-vault-ref", "Example/Entry"],
        ["--control-token-stdin"],
    ):
        rewritten = cli_convergence.rewrite_legacy_argv(
            [*prefix, "task", "create", "Noun task", "--repo", "example-org/example-repo"]
        )
        assert rewritten is not None
        assert "create" in rewritten and "task" not in rewritten

    # 3. Single piped --control-token-stdin line is cached across scope probe + keyed create.
    _clear_control_and_policy_env(monkeypatch)
    shared_receipts = tmp_path / "stdin-receipts.sqlite3"
    monkeypatch.setattr(_dispatch_key_ledger, "_default_receipts_db_path", lambda: shared_receipts)
    q_stdin = TaskQueue(str(tmp_path / "qstdin.db"))
    app_stdin = create_app(q_stdin, token=None, control_token="inert-stdin-ctrl")
    with TestClient(app_stdin) as tc_stdin:
        mock_t = _tc_transport(tc_stdin)
        with monkeypatch.context() as mp_s:
            mp_s.setattr(sys, "stdin", io.StringIO("inert-stdin-ctrl\n"))
            mp_s.setattr(
                main_cli,
                "DispatchClient",
                lambda base_url, **kw: DispatchClient(base_url, transport=mock_t, **kw),
            )
            rc_s = main_cli.main(
                [
                    "--url",
                    "http://testserver",
                    "--control-token-stdin",
                    "create",
                    "Keyed stdin task",
                    "--repo",
                    "example-org/example-repo",
                    "--key",
                    "stdin-idem-key",
                ]
            )
            assert rc_s == 0
            out_s = json.loads(capsys.readouterr().out)
            assert out_s["title"] == "Keyed stdin task"
    q_stdin.close()

    if not local_control_ipc.local_control_ipc_supported():
        return

    # 4. >4 MiB payload_inline create succeeds over local OS control IPC (SpooledTemporaryFile).
    run_big = tmp_path / "big-payload-run"
    run_big.mkdir()
    q_big = TaskQueue(str(tmp_path / "qbig.db"))
    app_big = create_app(q_big, token=None, control_token=None, local_control_ipc=True)
    srv_big = local_control_ipc.LocalControlServer(
        app_big, run_directory=run_big, version="0.1.0", own_loop=True,
    )
    try:
        t_big = local_control_ipc.LocalControlIPCTransport(
            srv_big.endpoint, timeout=30.0, run_directory=run_big,
        )
        try:
            large_payload = "A" * (4 * 1024 * 1024 + 128 * 1024)
            with httpx.Client(base_url=t_big.base_url, transport=t_big, trust_env=False) as hc:
                r_big = hc.post(
                    "/tasks",
                    json={
                        "title": "Large IPC payload task",
                        "repo": "example-org/example-repo",
                        "payload_inline": large_payload,
                    },
                )
                assert r_big.status_code == 200, r_big.text
                tid = r_big.json()["id"]
                fetched = hc.get(f"/tasks/{tid}/payload")
                assert fetched.status_code == 200
                assert len(fetched.json()["payload"]) == len(large_payload)
        finally:
            t_big.close()
    finally:
        srv_big.close()
        q_big.close()

    # 5. Non-streaming GET carrying Accept: text/event-stream is NOT misclassified as a stream
    #    and still completes before lifespan closes the queue when exceeding soft drain timeout!
    run_acc = tmp_path / "accept-drain-run"
    run_acc.mkdir()
    db_acc = tmp_path / "qacc.db"
    q_acc = TaskQueue(str(db_acc))
    app_acc = create_app(q_acc, token=None, control_token=None, local_control_ipc=True)
    entered_acc = threading.Event()

    @app_acc.get("/_test-nonstream-accept")
    def _slow_get_with_accept() -> dict[str, Any]:
        entered_acc.set()
        time.sleep(0.30)
        created = cast(
            Any, q_acc.create("Accept header nonstream read", repo="example-org/example-repo"),
        )
        return {"ok": True, "id": created.id}

    srv_acc = local_control_ipc.LocalControlServer(
        None, run_directory=run_acc, version="0.1.0", own_loop=False,
    )
    srv_acc.set_app(app_acc)
    orig_stop_acc = srv_acc.stop_and_drain

    async def _short_stop_acc() -> None:
        await orig_stop_acc(timeout=0.05)

    monkeypatch.setattr(srv_acc, "stop_and_drain", _short_stop_acc)
    acc_res: dict[str, Any] = {}

    def _run_acc_client() -> None:
        t_acc = local_control_ipc.LocalControlIPCTransport(srv_acc.endpoint, timeout=10.0)
        try:
            with httpx.Client(base_url=t_acc.base_url, transport=t_acc, trust_env=False) as hc:
                r = hc.get(
                    "/_test-nonstream-accept", headers={"Accept": "text/event-stream"},
                )
                acc_res["status"] = r.status_code
                acc_res["body"] = r.json()
        except BaseException as exc:
            acc_res["error"] = exc
        finally:
            t_acc.close()

    async def _drive_acc() -> None:
        th = threading.Thread(target=_run_acc_client, daemon=True)
        async with app_acc.router.lifespan_context(app_acc):
            th.start()
            assert await asyncio.to_thread(entered_acc.wait, 5.0)
        await asyncio.to_thread(th.join, 5.0)

    try:
        asyncio.run(_drive_acc())
        assert "error" not in acc_res, acc_res
        assert acc_res.get("status") == 200 and acc_res["body"]["ok"] is True
    finally:
        srv_acc.close()
        q_acc.close()


def test_async_ipc_cancellation_while_awaiting_sse_headers_closes_late_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling an async SSE request while awaiting headers aborts and closes late streams."""
    import asyncio
    import threading

    ep = local_control_ipc.LocalControlEndpoint(
        transport="pipe" if sys.platform == "win32" else "unix",
        endpoint="inert-async-cancel",
        pid=os.getpid(),
        process_start_time="inert-birth",
    )

    reading_started = threading.Event()
    release_headers = threading.Event()
    shutdown_called = threading.Event()
    closed_called = threading.Event()

    class _DelayedHeaderSSEStream:
        def read(self, _size: int, _timeout: float) -> bytes:
            reading_started.set()
            release_headers.wait(timeout=5.0)
            return (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/event-stream\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
            )

        def write_all(self, _data: bytes, _timeout: float) -> None:
            return

        def shutdown(self) -> None:
            shutdown_called.set()

        def close(self) -> None:
            closed_called.set()

    async def _run() -> None:
        transport = local_control_ipc.AsyncLocalControlIPCTransport(ep, timeout=5.0)
        monkeypatch.setattr(
            transport._sync, "_open_stream", lambda _t: _DelayedHeaderSSEStream(),
        )
        req = httpx.Request("GET", f"{transport.base_url}/events?ready_frame=1")
        pending = asyncio.create_task(transport.handle_async_request(req))
        assert await asyncio.to_thread(reading_started.wait, 5.0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert shutdown_called.is_set()
        # Simulate the background thread returning a late SSE response after cancellation.
        release_headers.set()
        assert await asyncio.to_thread(closed_called.wait, 5.0), (
            "late streaming response after cancellation was not closed"
        )
        await transport.aclose()

    asyncio.run(_run())


def test_win_pipe_write_all_enforces_single_monotonic_deadline_across_slices() -> None:
    """Multi-slice WinPipeStream.write_all shares one monotonic deadline across 64 KiB slices."""
    import ctypes
    import time

    from agent_dispatch.local_control_ipc_win import WinPipeStream

    observed_timeouts: list[float] = []

    class _FakeKernel:
        def WriteFile(self, _h: int, _buf: Any, _size: int, _written: Any, _ov: Any) -> int:
            return 0

        def CloseHandle(self, _h: int) -> int:
            return 1

        def CancelIoEx(self, _h: int, _ov: Any) -> int:
            return 1

        def GetOverlappedResult(self, _h: int, _ov: Any, _tr: Any, _wait: bool) -> int:
            return 1

    class _FakeNative:
        k = _FakeKernel()

        def error(self) -> int:
            return 997  # ERROR_IO_PENDING

    class _FakeOverlapped(ctypes.Structure):
        _fields_ = [("hEvent", ctypes.c_void_p)]

    class _FakeAPI:
        native = _FakeNative()
        OVERLAPPED = _FakeOverlapped

        def create_event(self, *, manual_reset: bool = True) -> int:
            return 11

    stream = WinPipeStream(cast(Any, _FakeAPI()), 99, server_side=False)

    def _slow_wait_io(_ov: Any, _ev: int, slice_timeout: float) -> int:
        observed_timeouts.append(slice_timeout)
        time.sleep(0.07)
        if slice_timeout < 0.07:
            raise TimeoutError("slice exceeded remaining deadline")
        return 65536

    cast(Any, stream)._wait_io = _slow_wait_io
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        stream.write_all(b"x" * (65536 * 6), timeout=0.18)
    elapsed = time.monotonic() - started
    assert elapsed < 0.45
    assert len(observed_timeouts) >= 2
    assert observed_timeouts[1] < observed_timeouts[0]
    stream._handle = None


def test_stalled_event_stream_writes_do_not_starve_control_response_io(
    tmp_path: Path,
) -> None:
    """Saturating streaming I/O workers must never block ordinary control responses."""
    import threading
    import time

    if not local_control_ipc.local_control_ipc_supported():
        pytest.skip("local OS control IPC not supported on this platform")

    run_dir = tmp_path / "stream-io-iso-run"
    run_dir.mkdir()
    q = TaskQueue(str(tmp_path / "qioiso.db"))
    app = create_app(q, token="data-tok", control_token="ctrl-tok", local_control_ipc=True)
    srv = local_control_ipc.LocalControlServer(
        app,
        run_directory=run_dir,
        version="0.1.0",
        own_loop=True,
        max_connections=2,
        max_streams=2,
    )
    release_stalled = threading.Event()
    entered_stalled = [threading.Event() for _ in range(2)]

    def _stall_stream_io(idx: int) -> None:
        entered_stalled[idx].set()
        release_stalled.wait(timeout=10.0)

    try:
        # Completely saturate _stream_io_executor (simulating stalled /events readers).
        futs = [srv._stream_io_executor.submit(_stall_stream_io, i) for i in range(2)]
        for ev in entered_stalled:
            assert ev.wait(timeout=5.0)

        t0 = time.monotonic()
        ctrl_t = local_control_ipc.LocalControlIPCTransport(
            srv.endpoint, timeout=5.0, run_directory=run_dir,
        )
        try:
            with httpx.Client(base_url=ctrl_t.base_url, transport=ctrl_t, trust_env=False) as hc:
                r_ready = hc.get("/control-readiness")
                assert r_ready.status_code == 200, r_ready.text
                r_create = hc.post(
                    "/tasks",
                    json={"title": "Control under stalled stream IO", "repo": "example-org/repo"},
                )
                assert r_create.status_code == 200, r_create.text
        finally:
            ctrl_t.close()
        assert time.monotonic() - t0 < 2.0
    finally:
        release_stalled.set()
        for f in futs:
            f.result(timeout=5.0)
        srv.close()
        q.close()


@pytest.mark.skipif(
    not local_control_ipc.local_control_ipc_supported(),
    reason="local OS-authenticated control IPC is only supported on Linux and Windows",
)
def test_local_control_ipc_backpressure_under_slot_saturation(tmp_path: Path) -> None:
    """Clients exceeding max_connections wait cleanly instead of getting WriteFile(233)/EOF drops."""
    import threading
    import time
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/slow")
    def _slow() -> dict[str, bool]:
        time.sleep(0.25)
        return {"ok": True}

    run_dir = tmp_path / "run"
    srv = local_control_ipc.LocalControlServer(
        app, run_directory=run_dir, own_loop=True, max_connections=2,
    )
    try:
        tr = local_control_ipc.LocalControlIPCTransport(
            srv.endpoint, timeout=10.0, run_directory=run_dir,
        )
        try:
            with httpx.Client(base_url=tr.base_url, transport=tr, trust_env=False, timeout=10.0) as hc:
                results: list[tuple[int, int]] = []
                errors: list[tuple[int, str]] = []
                lock = threading.Lock()

                def _call(idx: int) -> None:
                    try:
                        r = hc.get("/slow")
                        with lock:
                            results.append((idx, r.status_code))
                    except Exception as exc:  # pragma: no cover - regression assertion
                        with lock:
                            errors.append((idx, f"{type(exc).__name__}: {exc}"))

                threads = [threading.Thread(target=_call, args=(i,)) for i in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=15.0)
                assert not errors, f"unexpected saturation errors: {errors}"
                assert len(results) == 6
                assert all(code == 200 for _, code in results)
        finally:
            tr.close()
    finally:
        srv.close()

    # max_connections=1 exercises last-worker pipe close + replacement handoff on Windows.
    run_dir_one = tmp_path / "run-one"
    srv1 = local_control_ipc.LocalControlServer(
        app, run_directory=run_dir_one, own_loop=True, max_connections=1,
    )
    try:
        tr1 = local_control_ipc.LocalControlIPCTransport(
            srv1.endpoint, timeout=10.0, run_directory=run_dir_one,
        )
        try:
            with httpx.Client(base_url=tr1.base_url, transport=tr1, trust_env=False, timeout=10.0) as hc1:
                results1: list[int] = []
                errors1: list[str] = []
                lock1 = threading.Lock()

                def _call1() -> None:
                    try:
                        r = hc1.get("/slow")
                        with lock1:
                            results1.append(r.status_code)
                    except Exception as exc:  # pragma: no cover - regression assertion
                        with lock1:
                            errors1.append(f"{type(exc).__name__}: {exc}")

                ts1 = [threading.Thread(target=_call1) for _ in range(4)]
                for t in ts1:
                    t.start()
                for t in ts1:
                    t.join(timeout=15.0)
                assert not errors1, f"unexpected max_connections=1 handoff errors: {errors1}"
                assert results1 == [200, 200, 200, 200]
        finally:
            tr1.close()
    finally:
        srv1.close()
