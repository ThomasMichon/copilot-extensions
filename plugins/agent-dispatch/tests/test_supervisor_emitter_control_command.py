"""Focused inert-sentinel tests for supervisor-to-emitter control-command forwarding."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_dispatch import (
    client_control,
    config as dispatch_config,
    install_paths,
    pr_service_client,
    procutil,
    registrar_discovery,
    supervisor_registration,
)
from agent_dispatch.producers import emitter, emitter_managed, emitter_relevance
from agent_dispatch.registrar import RegistrarError
from agent_dispatch.registrations import RegistrationKind
from agent_dispatch.task_relevance_contract import emitter_spec_revision

SENTINEL_CMD = 'sentinel-helper --flag "Example/Inert Entry" --mode check'


def _pr_reviewer_emitter_reg(
    reg_id: str = "declared:test-plugin:pr-review-emitter",
    *,
    with_relevance: bool = True,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "id": "pr-review-emitter",
        "interval_seconds": 60,
        "pr_service_reviewer": {
            "target": "ado-review-target",
            "reviewer": "reviewer-sentinel",
            "provider": "azure-devops",
            "endpoint": "https://dev.azure.com/example-org",
            "expected_repo": "ExampleProject/example-repo",
            "task_label": "review-lane",
            "dispatch_repo": "dev.azure.com/example-org/ExampleProject/example-repo",
            "evaluator_ref": "declared:test-plugin:review-eval",
        },
    }
    if with_relevance:
        spec["relevance"] = {
            "builtin": "pr_service_reviewer",
            "batch_size": 25,
            "timeout_seconds": 30,
        }
    return {
        "id": reg_id,
        "kind": RegistrationKind.EMITTER,
        "machine": "sentinel-host",
        "env": "default",
        "spec": spec,
    }


def _command_emitter_reg(
    reg_id: str = "declared:test-plugin:cmd-emitter",
    *,
    with_relevance: bool = True,
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "id": "cmd-emitter",
        "interval_seconds": 60,
        "command": ["sentinel-producer", "--emit"],
        "task_output": "json",
    }
    if with_relevance:
        spec["relevance"] = {
            "command": ["sentinel-check", "--reconcile"],
            "batch_size": 10,
            "timeout_seconds": 30,
        }
    return {
        "id": reg_id,
        "kind": RegistrationKind.EMITTER,
        "machine": "sentinel-host",
        "env": "default",
        "spec": spec,
    }


def _write_service_env(root: Path, content: str) -> Path:
    path = root / "service.env"
    path.write_text(content, encoding="utf-8")
    return path


def test_resolve_emitter_control_token_command_reads_only_valid_command_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reads and expands ONLY AGENT_DISPATCH_CONTROL_TOKEN_COMMAND; absent, plaintext-only,
    malformed, oversized, or redirected service.env files fail closed with None."""
    # 1. Absent service.env -> None.
    assert install_paths.resolve_emitter_control_token_command(tmp_path) is None

    # 2. POSIX/systemd EnvironmentFile= parity: no $VAR expansion, strict whole-value unquoting.
    monkeypatch.setattr(install_paths, "os", SimpleNamespace(**{**vars(os), "name": "posix"}))
    _write_service_env(
        tmp_path,
        "# comment\n"
        "AGENT_DISPATCH_HOST=127.0.0.1\n"
        "AGENT_DISPATCH_TOKEN=sentinel-data-token\n"
        "AGENT_DISPATCH_CONTROL_TOKEN=sentinel-plaintext-never-copied\n"
        "SENTINEL_BIN=/opt/sentinel/bin\n"
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=/opt/sentinel/helper get "Inert/Entry" --lit "$SENTINEL_BIN"\n',
    )
    resolved_posix = install_paths.resolve_emitter_control_token_command(
        tmp_path, base_env={"PATH": "/usr/bin", "SENTINEL_BIN": "/ignored"},
    )
    assert resolved_posix == '/opt/sentinel/helper get "Inert/Entry" --lit "$SENTINEL_BIN"'
    assert shlex.split(resolved_posix) == ["/opt/sentinel/helper", "get", "Inert/Entry", "--lit", "$SENTINEL_BIN"]
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" not in os.environ

    # Systemd whole-value single and double quote stripping matches systemd EnvironmentFile=.
    _write_service_env(
        tmp_path,
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=\'/opt/sentinel/helper get "Inert/Entry"\'\n',
    )
    resolved_sq = install_paths.resolve_emitter_control_token_command(tmp_path, base_env={})
    assert resolved_sq == '/opt/sentinel/helper get "Inert/Entry"'
    assert shlex.split(resolved_sq) == ["/opt/sentinel/helper", "get", "Inert/Entry"]

    _write_service_env(
        tmp_path,
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="/opt/sentinel/helper get \\"Inert/Entry\\""\n',
    )
    resolved_dq = install_paths.resolve_emitter_control_token_command(tmp_path, base_env={})
    assert resolved_dq == '/opt/sentinel/helper get "Inert/Entry"'
    assert shlex.split(resolved_dq) == ["/opt/sentinel/helper", "get", "Inert/Entry"]

    # Ambiguous multi-segment POSIX quotes and line continuations fail closed.
    for bad_posix in (
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="/opt/sentinel/helper" get "Inert/Entry"\n',
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=/opt/sentinel/helper \\\n  get\n",
    ):
        _write_service_env(tmp_path, bad_posix)
        assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None

    # 3. Windows coordinator.ps1 parity: %VAR% expansion only (no $VAR), quotes preserved,
    #    overwritten earlier assignments skipped, and unencodable paths fail closed.
    monkeypatch.setattr(install_paths, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    _write_service_env(
        tmp_path,
        "Helper=%AGENT_DISPATCH_CONTROL_TOKEN%\n"
        "HELPER=C:/Sentinel/Clean\n"
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="%SystemRoot%/tool.exe" --dir "%HELPER%" --home "%USERPROFILE%/bin" --lit "$USERPROFILE"\n',
    )
    resolved_win = install_paths.resolve_emitter_control_token_command(
        tmp_path,
        base_env={"SystemRoot": "C:/Windows", "UserProfile": "C:/Users/sentinel"},
    )
    assert resolved_win == '"C:/Windows/tool.exe" --dir "C:/Sentinel/Clean" --home "C:/Users/sentinel/bin" --lit "$USERPROFILE"'
    assert shlex.split(resolved_win) == [
        "C:/Windows/tool.exe", "--dir", "C:/Sentinel/Clean", "--home", "C:/Users/sentinel/bin", "--lit", "$USERPROFILE",
    ]
    if sys.platform == "win32":
        # Native PowerShell coordinator.ps1 service.env parser parity check.
        ps_host = procutil.powershell_host()
        ps_file = tmp_path / "parse_service_env.ps1"
        ps_file.write_text(
            "$ErrorActionPreference = 'Stop'\n"
            "$env:SystemRoot = 'C:/Windows'\n"
            "$env:UserProfile = 'C:/Users/sentinel'\n"
            "foreach ($line in Get-Content -LiteralPath $args[0]) {\n"
            "  $t = $line.Trim(); if ($t -eq '' -or $t.StartsWith('#')) { continue }\n"
            "  $kv = $t -split '=', 2\n"
            "  if ($kv.Count -eq 2) { [Environment]::SetEnvironmentVariable($kv[0].Trim(), [Environment]::ExpandEnvironmentVariables($kv[1].Trim()), 'Process') }\n"
            "}\n"
            "[Console]::Out.Write($env:AGENT_DISPATCH_CONTROL_TOKEN_COMMAND)\n",
            encoding="utf-8",
        )
        completed = subprocess.run(
            [ps_host, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(ps_file), str(tmp_path / "service.env")],
            capture_output=True, text=True, check=True, timeout=30, **procutil.no_window_kwargs(),
        )
        assert shlex.split(completed.stdout) == shlex.split(resolved_win)

    # Unencodable surrogate-escaped env value returns None rather than raising UnicodeEncodeError.
    _write_service_env(tmp_path, "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=%SURROGATE_DIR%/helper\n")
    assert install_paths.resolve_emitter_control_token_command(
        tmp_path, base_env={"SURROGATE_DIR": "/bad/\udcff/dir"},
    ) is None

    # 4. Plaintext AGENT_DISPATCH_CONTROL_TOKEN alone (no _COMMAND) -> None!
    _write_service_env(tmp_path, "AGENT_DISPATCH_CONTROL_TOKEN=sentinel-plaintext-only\n")
    assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None

    # 4b. Direct or indirect expansion of plaintext credential keys -> fail closed (None)!
    for tainted_content, base in (
        (
            "AGENT_DISPATCH_CONTROL_TOKEN=sentinel-secret\n"
            'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=printf %s "%AGENT_DISPATCH_CONTROL_TOKEN%"\n',
            {},
        ),
        (
            "AGENT_DISPATCH_TOKEN=sentinel-data\n"
            "STEP1=%AGENT_DISPATCH_TOKEN%\n"
            "STEP2=%STEP1%\n"
            "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=echo %STEP2%\n",
            {},
        ),
        (
            'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=echo "%AGENT_DISPATCH_SHARED_CONTROL_TOKEN%"\n',
            {"AGENT_DISPATCH_SHARED_CONTROL_TOKEN": "sentinel-shared-secret"},
        ),
    ):
        _write_service_env(tmp_path, tainted_content)
        assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env=base) is None

    # 4c. Bounded transitive expansion: reject expansion bombs, ignore unrelated huge vars!
    bomb_lines = ["B0=" + ("x" * 128)]
    for i in range(1, 10):
        bomb_lines.append(f"B{i}=%B{i - 1}%%B{i - 1}%")
    # Unrelated bomb does not affect a clean command.
    _write_service_env(
        tmp_path,
        "\n".join([*bomb_lines, "SAFE_BIN=C:/Sentinel/Bin", 'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="%SAFE_BIN%/helper.exe" get\n']),
    )
    assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) == '"C:/Sentinel/Bin/helper.exe" get'
    # Bomb referenced by AGENT_DISPATCH_CONTROL_TOKEN_COMMAND fails closed.
    _write_service_env(
        tmp_path,
        "\n".join([*bomb_lines, "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=echo %B9%\n"]),
    )
    assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None
    monkeypatch.setattr(install_paths, "os", os)

    # 4d. Windows/handle owner rejection fails closed.
    _write_service_env(tmp_path, f"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND={SENTINEL_CMD}\n")
    orig_owner_check = install_paths._windows_handle_owner_trusted
    monkeypatch.setattr(install_paths, "_windows_handle_owner_trusted", lambda _fd: False)
    assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None
    monkeypatch.setattr(install_paths, "_windows_handle_owner_trusted", orig_owner_check)

    # 5. Empty, empty-executable, unparseable quotes, and malformed service.env lines -> fail closed (None).
    for bad_content in (
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=   \n",
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="" --flag\n',
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="   " --flag\n',
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="unterminated quote\n',
        "NOT A VALID ENV LINE\nAGENT_DISPATCH_CONTROL_TOKEN_COMMAND=sentinel-cmd\n",
    ):
        _write_service_env(tmp_path, bad_content)
        assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None

    # 5b. Existing profile readers still enforce regular-file validation in _parse_env_file().
    with pytest.raises(RegistrarError, match="regular file"):
        registrar_discovery._parse_env_file(tmp_path, strict=True, content=b"A=1\n")

    # 6. Oversized service.env -> fail closed (None).
    _write_service_env(
        tmp_path,
        f"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=sentinel-cmd\n# {'x' * (70 * 1024)}\n",
    )
    assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None

    # 7. Symlinked service.env -> fail closed (None).
    target = tmp_path / "other.env"
    target.write_text(f"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND={SENTINEL_CMD}\n", encoding="utf-8")
    link = tmp_path / "service.env"
    link.unlink()
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks unavailable in this environment")
    assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None


def test_subprocess_launcher_forwards_control_command_only_to_entitled_local_relevance_emitters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SubprocessLauncher injects ONLY AGENT_DISPATCH_CONTROL_TOKEN_COMMAND strictly for entitled
    local relevance-enabled emitter serve units; worker lanes, schedules, webhooks, non-relevance
    emitters, and remote targets stay isolated."""
    _write_service_env(
        tmp_path,
        "AGENT_DISPATCH_HOST=127.0.0.1\n"
        "AGENT_DISPATCH_TOKEN=sentinel-data-tok\n"
        "UNRELATED_SERVICE_VAR=must-not-leak\n"
        f"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND={SENTINEL_CMD}\n",
    )
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    for var in (
        "AGENT_DISPATCH_CONTROL_TOKEN",
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_URL",
        "AGENT_DISPATCH_ENDPOINT",
        "AGENT_DISPATCH_ROUTING_DIR",
        "AGENT_DISPATCH_RUN_DIR",
        "AGENT_DISPATCH_WSL_WINDOWS_CLIENT",
        "AGENT_DISPATCH_TASK_AUTHORITY",
        "UNRELATED_SERVICE_VAR",
    ):
        monkeypatch.delenv(var, raising=False)

    launched: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_spawn(command: list[str], *, instance: Any, **kwargs: Any) -> Any:
        _ = instance
        launched.append((list(command), dict(kwargs)))
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(supervisor_registration, "spawn_instance", _fake_spawn)
    launcher = supervisor_registration.SubprocessLauncher(cwd=str(tmp_path))

    # 1. Entitled local pr_service_reviewer emitter with relevance -> valid spec + --local CLI pin!
    pr_reg = _pr_reviewer_emitter_reg(with_relevance=True)
    emitter.validate_spec(pr_reg["spec"], resolve_resources=False)
    pr_cmd = supervisor_registration.build_command(
        pr_reg, python="python", materialize=lambda _k, _s: str(tmp_path / "pr.emitter.json"),
    )
    launcher.launch(pr_reg, pr_cmd)
    cmd1, kw1 = launched[-1]
    assert "--local" in cmd1 and cmd1.index("--local") < cmd1.index("emitter")
    env1 = kw1.get("env")
    assert isinstance(env1, dict)
    assert env1["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == SENTINEL_CMD
    assert env1[install_paths.CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV] == str(tmp_path)
    assert env1["AGENT_DISPATCH_ROUTING_DIR"] == str(tmp_path)
    assert env1["AGENT_DISPATCH_RUN_DIR"] == str(tmp_path / "run")
    assert "AGENT_DISPATCH_TASK_AUTHORITY" not in env1
    assert "AGENT_DISPATCH_HOST" not in env1
    assert "AGENT_DISPATCH_TOKEN" not in env1
    assert "UNRELATED_SERVICE_VAR" not in env1
    assert "AGENT_DISPATCH_CONTROL_TOKEN" not in env1
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" not in os.environ

    # 2. Entitled local command emitter with relevance -> valid spec + --local CLI pin!
    cmd_reg = _command_emitter_reg(with_relevance=True)
    emitter.validate_spec(cmd_reg["spec"], resolve_resources=False)
    cmd_argv = supervisor_registration.build_command(
        cmd_reg, python="python", materialize=lambda _k, _s: str(tmp_path / "cmd.emitter.json"),
    )
    launcher.launch(cmd_reg, cmd_argv)
    cmd2, kw2 = launched[-1]
    assert "--local" in cmd2 and cmd2.index("--local") < cmd2.index("emitter")
    env2 = kw2.get("env")
    assert isinstance(env2, dict)
    assert env2["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == SENTINEL_CMD
    assert "AGENT_DISPATCH_TASK_AUTHORITY" not in env2
    assert "UNRELATED_SERVICE_VAR" not in env2

    # 3. Non-entitled units MUST NOT receive env injection from service.env!
    non_entitled: list[tuple[dict[str, Any], list[str]]] = [
        # Non-relevance emitter
        (
            _pr_reviewer_emitter_reg(with_relevance=False),
            supervisor_registration.build_command(
                _pr_reviewer_emitter_reg(with_relevance=False),
                python="python",
                materialize=lambda _k, _s: str(tmp_path / "norel.emitter.json"),
            ),
        ),
        # Worker lane (supervised-lane)
        (
            {
                "id": "declared:test-plugin:worker-lane",
                "kind": RegistrationKind.SUPERVISED_LANE,
                "machine": "sentinel-host",
                "env": "default",
                "spec": {"labels": ["review-lane"], "interval": 30},
            },
            supervisor_registration.build_command(
                {
                    "id": "declared:test-plugin:worker-lane",
                    "kind": RegistrationKind.SUPERVISED_LANE,
                    "machine": "sentinel-host",
                    "env": "default",
                    "spec": {"labels": ["review-lane"], "interval": 30},
                },
                python="python",
            ),
        ),
        # Schedule producer
        (
            {
                "id": "declared:test-plugin:sched-1",
                "kind": RegistrationKind.SCHEDULE,
                "spec": {"id": "sched-1", "interval_seconds": 60, "title": "t"},
            },
            supervisor_registration.build_command(
                {
                    "id": "declared:test-plugin:sched-1",
                    "kind": RegistrationKind.SCHEDULE,
                    "spec": {"id": "sched-1", "interval_seconds": 60, "title": "t"},
                },
                python="python",
                materialize=lambda _k, _s: str(tmp_path / "sched.json"),
            ),
        ),
        # Webhook emitter
        (
            {
                "id": "declared:test-plugin:hook-1",
                "kind": RegistrationKind.EMITTER,
                "spec": {"host": "127.0.0.1", "port": 9331},
            },
            supervisor_registration.build_command(
                {
                    "id": "declared:test-plugin:hook-1",
                    "kind": RegistrationKind.EMITTER,
                    "spec": {"host": "127.0.0.1", "port": 9331},
                },
                python="python",
                materialize=lambda _k, _s: str(tmp_path / "hook.json"),
            ),
        ),
        # Shared/remote coordinator target (--shared)
        (
            pr_reg,
            supervisor_registration.build_command(
                pr_reg,
                python="python",
                materialize=lambda _k, _s: str(tmp_path / "shared.emitter.json"),
                target_args=("--shared",),
            ),
        ),
        # Explicit pinned --url target
        (
            pr_reg,
            supervisor_registration.build_command(
                pr_reg,
                python="python",
                materialize=lambda _k, _s: str(tmp_path / "url.emitter.json"),
                target_args=("--url", "http://127.0.0.1:9999"),
            ),
        ),
        # Mismatched --registration-id
        (
            pr_reg,
            [
                "python", "-m", "agent_dispatch", "emitter", "serve",
                str(tmp_path / "pr.emitter.json"), "--holder", "sentinel-host",
                "--registration-id", "declared:other:foreign",
            ],
        ),
        # Invalid relevance config (empty dict)
        (
            {
                "id": "declared:test-plugin:bad-rel",
                "kind": RegistrationKind.EMITTER,
                "spec": {
                    "id": "bad-rel",
                    "interval_seconds": 60,
                    "command": ["sentinel-producer"],
                    "task_output": "json",
                    "relevance": {},
                },
            },
            [
                "python", "-m", "agent_dispatch", "emitter", "serve",
                str(tmp_path / "bad.emitter.json"), "--holder", "sentinel-host",
                "--registration-id", "declared:test-plugin:bad-rel",
            ],
        ),
    ]
    for reg, cmd in non_entitled:
        launcher.launch(reg, cmd)
        assert launched[-1][1].get("env") is None, f"unexpected env injection for {reg['id']} / {cmd}"

    # 4. Non-local authority, explicit URL/ENDPOINT, redirected ROUTING/RUN dirs, or WSL client -> no injection!
    foreign_dir = tmp_path / "foreign-install"
    for env_key, env_val in (
        ("AGENT_DISPATCH_TASK_AUTHORITY", "central"),
        ("AGENT_DISPATCH_URL", "http://remote.example:9847"),
        ("AGENT_DISPATCH_ENDPOINT", "http://127.0.0.1:9999"),
        ("AGENT_DISPATCH_ROUTING_DIR", str(foreign_dir)),
        ("AGENT_DISPATCH_RUN_DIR", str(foreign_dir / "run")),
        ("AGENT_DISPATCH_WSL_WINDOWS_CLIENT", "1"),
    ):
        monkeypatch.setenv(env_key, env_val)
        launcher.launch(pr_reg, pr_cmd)
        assert launched[-1][1].get("env") is None, f"unexpected injection when {env_key}={env_val}"
        monkeypatch.delenv(env_key)

    # 5. Explicit ambient operator override is preserved (never overwritten by service.env).
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "explicit-operator-sentinel")
    launcher.launch(pr_reg, pr_cmd)
    assert launched[-1][1].get("env") is None


def test_forwarded_control_command_binds_strictly_to_discovered_installation_coordinator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A supervisor-forwarded control command is supplied ONLY when local discovery verifies
    the bound installation's coordinator URL, never on fallback host:port or redirected dirs."""
    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", SENTINEL_CMD)
    monkeypatch.setenv(install_paths.CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV, str(tmp_path))
    monkeypatch.delenv("AGENT_DISPATCH_CONTROL_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_ENDPOINT", raising=False)
    monkeypatch.setattr(dispatch_config, "_windows_application_discovery", lambda: False)

    def _resolver() -> str:
        return "sentinel-token"

    local_args = argparse.Namespace(local=True, url=None, shared=False, control_token=None)

    # 1. Verified routing URL from the bound installation -> allowed!
    monkeypatch.setattr(dispatch_config, "_routing_url", lambda: "http://127.0.0.1:54321")
    monkeypatch.setattr(dispatch_config, "_discover_local_endpoint", lambda: None)
    assert (
        client_control.control_token_source(
            local_args, _resolver, target_url="http://127.0.0.1:54321",
        )
        is _resolver
    )

    # 2. Target URL mismatches discovered URL -> withheld!
    assert (
        client_control.control_token_source(
            local_args, _resolver, target_url="http://127.0.0.1:9847",
        )
        is None
    )

    # 3. Discovery falls back (neither routing nor rendezvous established) -> withheld!
    monkeypatch.setattr(dispatch_config, "_routing_url", lambda: None)
    assert (
        client_control.control_token_source(
            local_args, _resolver, target_url="http://127.0.0.1:9847",
        )
        is None
    )

    # 4. Redirected ROUTING_DIR or RUN_DIR -> withheld even when routing_url answers!
    monkeypatch.setattr(dispatch_config, "_routing_url", lambda: "http://127.0.0.1:54321")
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(tmp_path / "other"))
    assert (
        client_control.control_token_source(
            local_args, _resolver, target_url="http://127.0.0.1:54321",
        )
        is None
    )
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(tmp_path / "other-run"))
    assert (
        client_control.control_token_source(
            local_args, _resolver, target_url="http://127.0.0.1:54321",
        )
        is None
    )


def test_emitter_external_subprocesses_strip_control_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """External command subprocesses spawned by emitter tick, side-load, relevance check, and
    managed grant resolution never receive AGENT_DISPATCH_CONTROL_TOKEN* from os.environ."""
    monkeypatch.setenv("AGENT_DISPATCH_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN", "sentinel-direct")
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", SENTINEL_CMD)
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_CONTROL_TOKEN", "sentinel-shared")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND", "sentinel-shared-cmd")
    monkeypatch.setenv("SAFE_AMBIENT_VAR", "keep-me")

    captured_envs: list[dict[str, str]] = []

    def _recording_runner(cmd: list[str], **kwargs: Any) -> Any:
        captured_envs.append(dict(kwargs.get("env") or {}))
        if "--emit" in cmd:
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if "--side-load" in cmd:
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if "--reconcile" in cmd:
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "version": 1,
                    "observations": [{
                        "task_id": "t-1",
                        "verdict": "needed",
                        "reason": "still active",
                        "observation_ref": "obs-1",
                    }],
                }),
                stderr="",
            )
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    class _FakeClient:
        def acquire_schedule_lease(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"granted": True, "lease": {"holder": "h"}}

        def create(self, title: str, **fields: Any) -> dict[str, Any]:
            return {"id": "t-1", "title": title, **fields}

        def relevance_snapshots(self, task_ids: list[str], *, registration_id: str) -> dict[str, Any]:
            return {
                tid: {
                    "result": {
                        "task_id": tid,
                        "registration_id": registration_id,
                        "source": "emitter",
                        "origin_ref": "cmd-emitter",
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
                    "result": {"task_id": r["task_id"], "request_id": r["request_id"], "verdict": r["verdict"]}
                }
                for r in reports
            }

    spec: dict[str, Any] = {
        "id": "cmd-emitter",
        "interval_seconds": 60,
        "command": ["sentinel-producer", "--emit"],
        "task_output": "json",
        "env": {
            "AGENT_DISPATCH_CONTROL_TOKEN": "spec-injected-direct",
            "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND": "spec-injected-cmd",
            "SPEC_SAFE_VAR": "keep-spec",
        },
        "side_load": {"command": ["sentinel-producer", "--side-load", "{change_ref}"]},
        "relevance": {
            "command": ["sentinel-check", "--reconcile"],
            "batch_size": 5,
            "timeout_seconds": 30,
        },
        "managed_producer": {
            "grant_command": ["sentinel-grant", "--fetch"],
            "timeout_seconds": 15,
        },
    }
    client = _FakeClient()

    # 1. emitter.run_tick (spec["command"])
    emitter.run_tick(
        client,  # type: ignore[arg-type]
        {k: v for k, v in spec.items() if k not in {"relevance", "managed_producer"}},
        holder="h",
        runner=_recording_runner,
    )
    # 2. emitter.run_side_load (side_load["command"])
    emitter.run_side_load(
        client,
        {"id": "reg-1", "kind": "emitter", "spec": {k: v for k, v in spec.items() if k not in {"relevance", "managed_producer"}}},
        "ref-1",
        runner=_recording_runner,
    )
    # 3. emitter_relevance.reconcile_receipts (relevance["command"])
    emitter._append_receipts("cmd-emitter", [{"id": "t-1", "dedup_key": "dk-1", "status": "queued"}])
    emitter_relevance.reconcile_receipts(
        client,  # type: ignore[arg-type]
        spec,
        registration_id="declared:test:cmd-emitter",
        runner=_recording_runner,
    )
    # 4. emitter_managed.load_grant (managed_producer["grant_command"])
    with pytest.raises(ValueError, match="grant resolution failed"):
        emitter_managed.load_grant(client, spec, runner=_recording_runner)

    # 5. PRServiceClient._bearer_token (external PR-service credential_command)
    pr_client_envs: list[dict[str, str]] = []

    def _fake_pr_subprocess_run(_cmd: list[str], **kwargs: Any) -> Any:
        pr_client_envs.append(dict(kwargs.get("env") or {}))
        return SimpleNamespace(returncode=0, stdout="sentinel-pr-bearer\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_pr_subprocess_run)
    helper_path = tmp_path / "pr-cred-helper"
    conn = pr_service_client.PRServiceConnectionConfig(
        url="https://pr-service.example",
        credential_command=(str(helper_path), "--get"),
    )
    pr_client = pr_service_client.PRServiceClient(conn)
    assert pr_client._bearer_token() == "sentinel-pr-bearer"
    assert len(pr_client_envs) == 1

    # 6. procutil.agent_worktrees_environment (used by resolve_execution_resources)
    wt_env = procutil.agent_worktrees_environment()

    assert len(captured_envs) == 4
    forbidden = {
        "AGENT_DISPATCH_CONTROL_TOKEN",
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN",
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND",
    }
    for seen in captured_envs:
        upper_keys = {k.upper() for k in seen}
        assert not (upper_keys & forbidden), f"control credential leaked to external command: {upper_keys & forbidden}"
        assert seen.get("SAFE_AMBIENT_VAR") == "keep-me"
        assert seen.get("SPEC_SAFE_VAR") == "keep-spec"
    for seen in [*pr_client_envs, wt_env]:
        upper_keys = {k.upper() for k in seen}
        assert not (upper_keys & forbidden), f"control credential leaked to helper subprocess: {upper_keys & forbidden}"
        assert seen.get("SAFE_AMBIENT_VAR") == "keep-me"
