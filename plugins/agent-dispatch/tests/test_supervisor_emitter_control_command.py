"""Focused inert-sentinel tests for supervisor-to-emitter control-command forwarding."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from agent_dispatch import (
    __main__ as main_cli,
    client_control,
    config as dispatch_config,
    emitter_control_env,
    install_paths,
    pr_service_client,
    procutil,
    producers_cli,
    registrar_discovery,
    supervisor_registration,
)
from agent_dispatch.producers import emitter, emitter_managed, emitter_relevance
from agent_dispatch.registrar import RegistrarError
from agent_dispatch.registrations import RegistrationKind
from agent_dispatch.task_relevance_contract import (
    RELEVANCE_EFFECTIVE_SCOPE,
    RELEVANCE_PATH,
    RELEVANCE_PROTOCOL,
    RELEVANCE_SCOPE,
    emitter_spec_revision,
)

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

    # Systemd semicolon comments and whole-value single/double quote unquoting match EnvironmentFile=.
    _write_service_env(
        tmp_path,
        "; systemd semicolon comment\n"
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=\'/opt/sentinel/helper get "Inert/Entry"\'\n',
    )
    resolved_sq = install_paths.resolve_emitter_control_token_command(tmp_path, base_env={})
    assert resolved_sq == '/opt/sentinel/helper get "Inert/Entry"'
    assert shlex.split(resolved_sq) == ["/opt/sentinel/helper", "get", "Inert/Entry"]
    # Coordinator lazy-startup/cutover overlay parses the same declaration identically on POSIX.
    for strict_mode in (False, True):
        overlay_posix: dict[str, str] = {"SENTINEL_BIN": "/ignored"}
        install_paths.apply_service_env_overlay(overlay_posix, tmp_path, strict=strict_mode)
        assert overlay_posix["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == resolved_sq

    # Double-quoted systemd values unescape \", \\, \$, \` and preserve other backslash pairs (\p, \').
    _write_service_env(
        tmp_path,
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="/opt/sentinel/helper get \\"Inert/Entry\\" --pat \\"a\\pb\\" --apos \\"x\\\'y\\""\n',
    )
    resolved_dq = install_paths.resolve_emitter_control_token_command(tmp_path, base_env={})
    assert resolved_dq == '/opt/sentinel/helper get "Inert/Entry" --pat "a\\pb" --apos "x\\\'y"'
    assert shlex.split(resolved_dq) == [
        "/opt/sentinel/helper", "get", "Inert/Entry", "--pat", "a\\pb", "--apos", "x\\'y",
    ]

    # Unquoted single-line systemd values decode backslash pairs (e.g. \" -> ") identically across paths.
    _write_service_env(
        tmp_path,
        r'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=/opt/sentinel/helper --name \"Inert Entry\"' + "\n",
    )
    resolved_uq_bs = install_paths.resolve_emitter_control_token_command(tmp_path, base_env={})
    assert resolved_uq_bs == '/opt/sentinel/helper --name "Inert Entry"'
    assert shlex.split(resolved_uq_bs) == ["/opt/sentinel/helper", "--name", "Inert Entry"]
    for strict_mode in (False, True):
        overlay_bs: dict[str, str] = {}
        install_paths.apply_service_env_overlay(overlay_bs, tmp_path, strict=strict_mode)
        assert overlay_bs["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == resolved_uq_bs

    # Ambiguous multi-segment POSIX quotes, multiline quoted values, and line continuations fail closed
    # for emitter forwarding, while strict coordinator capture preserves quoted-executable legacy commands.
    for bad_posix in (
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="/opt/sentinel/helper" get "Inert/Entry"\n',
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=/opt/sentinel/helper \\\n  get\n",
        'OTHER="multiline start\nAGENT_DISPATCH_CONTROL_TOKEN_COMMAND=/opt/sentinel/evil\n"\n',
    ):
        _write_service_env(tmp_path, bad_posix)
        assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None
    _write_service_env(
        tmp_path,
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="/opt/sentinel/helper" get "Inert/Entry"\n',
    )
    for strict_mode in (False, True):
        handoff_coord = install_paths.coordinator_service_environment({}, tmp_path, strict=strict_mode)
        assert handoff_coord["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == '"/opt/sentinel/helper" get "Inert/Entry"'

    # 3. Windows coordinator.ps1 parity: UTF-8 BOM stripped, %VAR% expansion only (no $VAR),
    #    quotes preserved, overwritten earlier assignments skipped, unencodable paths fail closed.
    monkeypatch.setattr(install_paths, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    bom_service_env = (
        "\ufeff# BOM-prefixed comment\n"
        "LITERAL=expanded-if-dollar-used\n"
        "Helper=%AGENT_DISPATCH_CONTROL_TOKEN%\n"
        "HELPER=C:/Sentinel/$LITERAL\n"
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="%SystemRoot%/tool.exe" --dir "%HELPER%" --home "%USERPROFILE%/bin" --lit "$USERPROFILE"\n'
        "HELPER=C:/Reassigned/After/Command\n"
    )
    (tmp_path / "service.env").write_bytes(bom_service_env.encode("utf-8"))
    resolved_win = install_paths.resolve_emitter_control_token_command(
        tmp_path,
        base_env={"SystemRoot": "C:/Windows", "UserProfile": "C:/Users/sentinel"},
    )
    assert resolved_win == '"C:/Windows/tool.exe" --dir "C:/Sentinel/$LITERAL" --home "C:/Users/sentinel/bin" --lit "$USERPROFILE"'
    assert shlex.split(resolved_win) == [
        "C:/Windows/tool.exe", "--dir", "C:/Sentinel/$LITERAL", "--home", "C:/Users/sentinel/bin", "--lit", "$USERPROFILE",
    ]
    # Coordinator lazy-startup/cutover overlay produces identical argv on Windows
    # (including BOM, indirect $LITERAL in helper var, post-command reassignment,
    # empty-value deletion, and repeated declarations with settings between them).
    win_repeated = (
        bom_service_env
        + "MID_CMD=%AGENT_DISPATCH_CONTROL_TOKEN_COMMAND%\n"
        + 'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="%SystemRoot%/second.exe" --final\n'
        + "END_CMD=%AGENT_DISPATCH_CONTROL_TOKEN_COMMAND%\n"
    )
    (tmp_path / "service.env").write_bytes(win_repeated.encode("utf-8"))
    overlay_win_best: dict[str, str] = {
        "SYSTEMROOT": "C:/Windows",
        "USERPROFILE": "C:/Users/sentinel",
    }
    install_paths.apply_service_env_overlay(overlay_win_best, tmp_path, strict=False)
    assert overlay_win_best["MID_CMD"] == resolved_win
    assert overlay_win_best["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == '"C:/Windows/second.exe" --final'
    assert overlay_win_best["END_CMD"] == '"C:/Windows/second.exe" --final'
    overlay_win_strict: dict[str, str] = {
        "SYSTEMROOT": "C:/Windows",
        "USERPROFILE": "C:/Users/sentinel",
    }
    install_paths.apply_service_env_overlay(overlay_win_strict, tmp_path, strict=True)
    assert overlay_win_strict["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == '"C:/Windows/second.exe" --final'
    assert overlay_win_strict["END_CMD"] == '"C:/Windows/second.exe" --final'

    # Ordinary strict settings preserve _parse_env_file dict semantics (reassigned BASE applies to DB).
    _write_service_env(
        tmp_path,
        "BASE=C:/Old\n"
        "AGENT_DISPATCH_DB=%BASE%/tasks.db\n"
        "BASE=C:/New\n",
    )
    strict_db_env: dict[str, str] = {}
    install_paths.apply_service_env_overlay(strict_db_env, tmp_path, strict=True)
    assert strict_db_env["AGENT_DISPATCH_DB"] == "C:/New/tasks.db"

    # Best-effort overlay clears an earlier control command when a replacement declaration is rejected
    # (over-limit on Windows, unsupported quoting on POSIX), while keeping ordinary settings intact.
    _write_service_env(
        tmp_path,
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="C:/Sentinel/first.exe"\n'
        "B0=" + ("x" * 2048) + "\n"
        "B1=%B0%%B0%%B0%%B0%%B0%\n"
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=%B1%\n"
        "AGENT_DISPATCH_HOST=127.0.0.1\n",
    )
    best_clear_win: dict[str, str] = {}
    install_paths.apply_service_env_overlay(best_clear_win, tmp_path, strict=False)
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" not in best_clear_win
    assert best_clear_win["AGENT_DISPATCH_HOST"] == "127.0.0.1"

    monkeypatch.setattr(install_paths, "os", SimpleNamespace(**{**vars(os), "name": "posix"}))
    _write_service_env(
        tmp_path,
        'OTHER="multiline start\n'
        'AGENT_DISPATCH_HOST=127.0.0.1\n'
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=/opt/sentinel/first\n'
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="/opt/sentinel/bad" trailing\n',
    )
    best_clear_posix: dict[str, str] = {}
    install_paths.apply_service_env_overlay(best_clear_posix, tmp_path, strict=False)
    assert best_clear_posix["AGENT_DISPATCH_HOST"] == "127.0.0.1"
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" not in best_clear_posix
    monkeypatch.setattr(install_paths, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))

    # Legacy Windows supervisor handoff scrubs BOTH old ($VAR-expanded) and new (%VAR%-only)
    # control commands while preserving explicit supervisor-profile overrides.
    _write_service_env(
        tmp_path,
        "LITERAL=old-expanded\n"
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=tool --lit "$LITERAL"\n',
    )
    handoff_old = {
        "LITERAL": "old-expanded",
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND": 'tool --lit "old-expanded"',
    }
    removed_old = install_paths.scrub_leaked_coordinator_env(handoff_old, tmp_path)
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" in removed_old
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" not in handoff_old
    handoff_profile = {
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND": 'tool --lit "old-expanded"',
    }
    removed_profile = install_paths.scrub_leaked_coordinator_env(
        handoff_profile,
        tmp_path,
        profile_values={"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND": 'tool --lit "old-expanded"'},
    )
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" not in removed_profile
    assert handoff_profile["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == 'tool --lit "old-expanded"'

    # Empty Windows assignment removes the variable from expansion (matching .NET SetEnvironmentVariable).
    _write_service_env(
        tmp_path,
        "CLEARED=C:/Before\n"
        "CLEARED=\n"
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND=tool --arg "%CLEARED%"\n',
    )
    assert install_paths.resolve_emitter_control_token_command(
        tmp_path, base_env={"CLEARED": "C:/Inherited"},
    ) == 'tool --arg "%CLEARED%"'

    # Stale supervisor-forwarded command is cleared if removed from service.env; unmarked override kept.
    _write_service_env(tmp_path, "AGENT_DISPATCH_HOST=127.0.0.1\n")
    cleared = install_paths.coordinator_service_environment(
        {
            "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND": SENTINEL_CMD,
            install_paths.CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV: str(tmp_path),
        },
        tmp_path,
        strict=False,
    )
    assert "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND" not in cleared
    assert install_paths.CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV not in cleared
    preserved = install_paths.coordinator_service_environment(
        {"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND": "explicit-operator-sentinel"},
        tmp_path,
        strict=False,
    )
    assert preserved["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == "explicit-operator-sentinel"
    # Rewrite BOM-less non-ASCII UTF-8 service.env and run the actual shipped coordinator.ps1
    # under Windows PowerShell 5.1 (powershell.exe) to verify native UTF-8 parsing parity.
    non_ascii_env = (
        "# BOM-less UTF-8 comment\n"
        "LITERAL=expanded-if-dollar-used\n"
        "Helper=%AGENT_DISPATCH_CONTROL_TOKEN%\n"
        "HELPER=C:/Sentinel/$LITERAL\n"
        'AGENT_DISPATCH_CONTROL_TOKEN_COMMAND="%SystemRoot%/tool.exe" get "Example/Caf\u00e9 Entry" --dir "%HELPER%" --home "%USERPROFILE%/bin" --lit "$USERPROFILE"\n'
        "HELPER=C:/Reassigned/After/Command\n"
    )
    (tmp_path / "service.env").write_bytes(non_ascii_env.encode("utf-8"))
    resolved_non_ascii = install_paths.resolve_emitter_control_token_command(
        tmp_path,
        base_env={"SystemRoot": "C:/Windows", "UserProfile": "C:/Users/sentinel"},
    )
    assert resolved_non_ascii is not None
    assert "Caf\u00e9 Entry" in resolved_non_ascii
    if sys.platform == "win32":
        ps51 = shutil.which("powershell.exe") or procutil.powershell_host()
        launcher_dir = tmp_path / "shipped-launchers"
        launcher_dir.mkdir()
        shipped_coord = (
            Path(__file__).resolve().parents[1]
            / "src" / "agent_dispatch" / "service_launchers" / "coordinator.ps1"
        )
        shutil.copy2(shipped_coord, launcher_dir / "coordinator.ps1")
        (launcher_dir / "runtime.ps1").write_text(
            "function Resolve-DispatchServicePython { param([string]$RuntimePython) return $RuntimePython }\n",
            encoding="utf-8",
        )
        probe_out = tmp_path / "coord-probe-out.txt"
        probe_py = tmp_path / "probe_coord_env.py"
        probe_py.write_text(
            "import os, pathlib, sys\n"
            "if any('windows_policy' in a for a in sys.argv):\n"
            "    pathlib.Path(os.environ['COORD_PROBE_OUT']).write_text("
            "os.environ.get('AGENT_DISPATCH_CONTROL_TOKEN_COMMAND', ''), encoding='utf-8')\n"
            "    raise SystemExit(3)\n"
            "raise SystemExit(0)\n",
            encoding="utf-8",
        )
        probe_cmd = tmp_path / "probe-python.cmd"
        probe_cmd.write_text(
            f'@echo off\r\n"{sys.executable}" "{probe_py}" %*\r\n',
            encoding="ascii",
        )
        ps_env = {
            **os.environ,
            "SystemRoot": "C:/Windows",
            "USERPROFILE": "C:/Users/sentinel",
            "COORD_PROBE_OUT": str(probe_out),
        }
        res = subprocess.run(
            [
                ps51, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(launcher_dir / "coordinator.ps1"),
                "-InstallDir", str(tmp_path),
                "-RuntimePython", str(probe_cmd),
                "-RuntimeSlot", str(tmp_path),
            ],
            env=ps_env, capture_output=True, text=True, check=False, timeout=30,
            **procutil.no_window_kwargs(),
        )
        assert res.returncode == 3, res.stdout + res.stderr
        captured_cmd = probe_out.read_text(encoding="utf-8")
        assert shlex.split(captured_cmd) == shlex.split(resolved_non_ascii)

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

    # 4d. Windows/handle owner rejection fails closed; POSIX group/world-writable files fail closed.
    env_p = _write_service_env(tmp_path, f"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND={SENTINEL_CMD}\n")
    orig_owner_check = emitter_control_env.windows_handle_owner_trusted
    monkeypatch.setattr(install_paths, "_windows_handle_owner_trusted", lambda _fd: False)
    assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None
    monkeypatch.setattr(install_paths, "_windows_handle_owner_trusted", orig_owner_check)
    if os.name != "nt":
        env_p.chmod(0o660)
        try:
            assert install_paths.resolve_emitter_control_token_command(tmp_path, base_env={}) is None
        finally:
            env_p.chmod(0o600)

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


@pytest.mark.skipif(
    sys.platform != "win32" and not sys.platform.startswith("linux"),
    reason="automatic supervisor-to-emitter forwarding is supported only on Windows and Linux",
)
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
        "AGENT_DISPATCH_FAILOVER_MACHINE",
        "AGENT_DISPATCH_SHARED_URL",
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
        pr_reg, python=sys.executable, materialize=lambda _k, _s: str(tmp_path / "pr.emitter.json"),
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
        cmd_reg, python=sys.executable, materialize=lambda _k, _s: str(tmp_path / "cmd.emitter.json"),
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
                python=sys.executable,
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
                python=sys.executable,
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
                python=sys.executable,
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
                python=sys.executable,
                materialize=lambda _k, _s: str(tmp_path / "hook.json"),
            ),
        ),
        # Shared/remote coordinator target (--shared)
        (
            pr_reg,
            supervisor_registration.build_command(
                pr_reg,
                python=sys.executable,
                materialize=lambda _k, _s: str(tmp_path / "shared.emitter.json"),
                target_args=("--shared",),
            ),
        ),
        # Explicit pinned --url target
        (
            pr_reg,
            supervisor_registration.build_command(
                pr_reg,
                python=sys.executable,
                materialize=lambda _k, _s: str(tmp_path / "url.emitter.json"),
                target_args=("--url", "http://127.0.0.1:9999"),
            ),
        ),
        # Mismatched --registration-id
        (
            pr_reg,
            [
                sys.executable, "-m", "agent_dispatch", "emitter", "serve",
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
                sys.executable, "-m", "agent_dispatch", "emitter", "serve",
                str(tmp_path / "bad.emitter.json"), "--holder", "sentinel-host",
                "--registration-id", "declared:test-plugin:bad-rel",
            ],
        ),
        # Invalid relevance timeout causing OverflowError in math.isfinite
        (
            {
                "id": "declared:test-plugin:overflow-rel",
                "kind": RegistrationKind.EMITTER,
                "spec": {
                    "id": "overflow-rel",
                    "interval_seconds": 60,
                    "command": ["sentinel-producer"],
                    "task_output": "json",
                    "relevance": {
                        "command": ["sentinel-check"],
                        "batch_size": 5,
                        "timeout_seconds": 10**400,
                    },
                },
            },
            [
                sys.executable, "-m", "agent_dispatch", "emitter", "serve",
                str(tmp_path / "overflow.emitter.json"), "--holder", "sentinel-host",
                "--registration-id", "declared:test-plugin:overflow-rel",
            ],
        ),
        # Invalid relevance repository resource raising RegistrarError
        (
            {
                "id": "declared:test-plugin:bad-repo-rel",
                "kind": RegistrationKind.EMITTER,
                "spec": {
                    "id": "bad-repo-rel",
                    "interval_seconds": 60,
                    "command": ["sentinel-producer"],
                    "task_output": "json",
                    "relevance": {
                        "command": ["repo:bad name!/script.py"],
                        "batch_size": 5,
                        "timeout_seconds": 30,
                    },
                },
            },
            [
                sys.executable, "-m", "agent_dispatch", "emitter", "serve",
                str(tmp_path / "badrepo.emitter.json"), "--holder", "sentinel-host",
                "--registration-id", "declared:test-plugin:bad-repo-rel",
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

    # 4b. Legacy failover configured without explicit --local / local authority -> preserve failover routing!
    for failover_key, failover_val in (
        ("AGENT_DISPATCH_FAILOVER_MACHINE", "peer-box"),
        ("AGENT_DISPATCH_SHARED_URL", "https://shared.example"),
    ):
        monkeypatch.setenv(failover_key, failover_val)
        launcher.launch(pr_reg, pr_cmd)
        fo_cmd, fo_kw = launched[-1]
        assert fo_kw.get("env") is None, f"unexpected injection with legacy failover {failover_key}"
        assert "--local" not in fo_cmd, f"unexpected --local pin breaking {failover_key} failover"
        # Explicit --local in argv still opts in to local forwarding even when failover vars exist.
        pr_local_cmd = supervisor_registration.build_command(
            pr_reg,
            python=sys.executable,
            materialize=lambda _k, _s: str(tmp_path / "pr-local.emitter.json"),
            target_args=("--local",),
        )
        launcher.launch(pr_reg, pr_local_cmd)
        assert isinstance(launched[-1][1].get("env"), dict)
        assert launched[-1][1]["env"]["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == SENTINEL_CMD
        monkeypatch.delenv(failover_key)

    # 5. Explicit ambient operator override is preserved (never overwritten by service.env).
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "explicit-operator-sentinel")
    launcher.launch(pr_reg, pr_cmd)
    assert launched[-1][1].get("env") is None
    monkeypatch.delenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND")


def test_subprocess_launcher_skips_forwarding_on_unsupported_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unsupported macOS launches leave BOTH env and command arguments (no --local) unchanged."""
    _write_service_env(tmp_path, f"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND={SENTINEL_CMD}\n")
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
    ):
        monkeypatch.delenv(var, raising=False)
    launched: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_spawn(command: list[str], *, instance: Any, **kwargs: Any) -> Any:
        _ = instance
        launched.append((list(command), dict(kwargs)))
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(supervisor_registration, "spawn_instance", _fake_spawn)
    orig_plat = sys.platform
    monkeypatch.setattr(sys, "platform", "darwin")
    try:
        pr_reg = _pr_reviewer_emitter_reg(with_relevance=True)
        pr_cmd = supervisor_registration.build_command(
            pr_reg, python=sys.executable, materialize=lambda _k, _s: str(tmp_path / "pr.emitter.json"),
        )
        supervisor_registration.SubprocessLauncher(cwd=str(tmp_path)).launch(pr_reg, pr_cmd)
        mac_cmd, mac_kw = launched[-1]
        assert mac_kw.get("env") is None
        assert "--local" not in mac_cmd
    finally:
        monkeypatch.setattr(sys, "platform", orig_plat)


def test_mixed_version_rollback_blocks_forwarding_to_older_emitter_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """During mixed-version rollback, a newer supervisor must NOT forward the control command
    or pin --local to an older emitter slot lacking coordinator-verification and helper-stripping
    safeguards; a sibling slot carrying both safeguards still receives forwarding."""
    _write_service_env(tmp_path, f"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND={SENTINEL_CMD}\n")
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    for var in (
        "AGENT_DISPATCH_CONTROL_TOKEN",
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_URL",
        "AGENT_DISPATCH_ENDPOINT",
        "AGENT_DISPATCH_FAILOVER_MACHINE",
        "AGENT_DISPATCH_SHARED_URL",
        "AGENT_DISPATCH_ROUTING_DIR",
        "AGENT_DISPATCH_RUN_DIR",
        "AGENT_DISPATCH_WSL_WINDOWS_CLIENT",
        "AGENT_DISPATCH_TASK_AUTHORITY",
        "PYTHONPATH",
        "PYTHONHOME",
    ):
        monkeypatch.delenv(var, raising=False)

    launched: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_spawn(command: list[str], *, instance: Any, **kwargs: Any) -> Any:
        _ = instance
        launched.append((list(command), dict(kwargs)))
        return SimpleNamespace(pid=5151)

    monkeypatch.setattr(supervisor_registration, "spawn_instance", _fake_spawn)
    launcher = supervisor_registration.SubprocessLauncher(cwd=str(tmp_path))
    pr_reg = _pr_reviewer_emitter_reg(with_relevance=True)

    # 1. Unqualified PATH command ("python") fails closed.
    bare_cmd = supervisor_registration.build_command(
        pr_reg, python="python", materialize=lambda _k, _s: str(tmp_path / "bare.emitter.json"),
    )
    launcher.launch(pr_reg, bare_cmd)
    assert launched[-1][1].get("env") is None
    assert "--local" not in launched[-1][0]

    # 2. Rolled-back older Windows slot lacking emitter_control_env.py fails closed.
    old_win_prefix = tmp_path / "versions" / "0.9.0" / ".venv"
    old_win_py = old_win_prefix / "Scripts" / "python.exe"
    old_win_py.parent.mkdir(parents=True)
    old_win_py.write_bytes(b"")
    old_win_pkg = old_win_prefix / "Lib" / "site-packages" / "agent_dispatch"
    old_win_pkg.mkdir(parents=True)
    (old_win_pkg / "__init__.py").write_text("", encoding="utf-8")
    old_win_cmd = supervisor_registration.build_command(
        pr_reg, python=str(old_win_py), materialize=lambda _k, _s: str(tmp_path / "old-win.emitter.json"),
    )
    launcher.launch(pr_reg, old_win_cmd)
    assert launched[-1][1].get("env") is None
    assert "--local" not in launched[-1][0]

    # 3. Rolled-back older POSIX slot lacking emitter_control_env.py fails closed.
    old_posix_prefix = tmp_path / "versions" / "0.9.0-posix" / ".venv"
    old_posix_py = old_posix_prefix / "bin" / "python"
    old_posix_py.parent.mkdir(parents=True)
    old_posix_py.write_bytes(b"")
    old_posix_pkg = old_posix_prefix / "lib" / "python3.12" / "site-packages" / "agent_dispatch"
    old_posix_pkg.mkdir(parents=True)
    (old_posix_pkg / "__init__.py").write_text("", encoding="utf-8")
    old_posix_cmd = supervisor_registration.build_command(
        pr_reg, python=str(old_posix_py), materialize=lambda _k, _s: str(tmp_path / "old-posix.emitter.json"),
    )
    launcher.launch(pr_reg, old_posix_cmd)
    assert launched[-1][1].get("env") is None
    assert "--local" not in launched[-1][0]

    # 4. Partial slot missing safeguard markers or client_control.py fails closed.
    partial_prefix = tmp_path / "versions" / "0.9.5" / ".venv"
    partial_py = partial_prefix / "Scripts" / "python.exe"
    partial_py.parent.mkdir(parents=True)
    partial_py.write_bytes(b"")
    partial_pkg = partial_prefix / "Lib" / "site-packages" / "agent_dispatch"
    partial_pkg.mkdir(parents=True)
    (partial_pkg / "emitter_control_env.py").write_text("# incomplete\n", encoding="utf-8")
    partial_cmd = supervisor_registration.build_command(
        pr_reg, python=str(partial_py), materialize=lambda _k, _s: str(tmp_path / "partial.emitter.json"),
    )
    launcher.launch(pr_reg, partial_cmd)
    assert launched[-1][1].get("env") is None
    assert "--local" not in launched[-1][0]

    # 5. Capable sibling slot carrying both safeguards receives forwarding + --local pin!
    src_pkg = Path(emitter_control_env.__file__).resolve().parent
    new_prefix = tmp_path / "versions" / "1.1.0" / ".venv"
    new_py = (
        new_prefix / "Scripts" / "python.exe"
        if os.name == "nt"
        else new_prefix / "bin" / "python"
    )
    new_py.parent.mkdir(parents=True)
    new_py.write_bytes(b"")
    new_pkg = (
        new_prefix / "Lib" / "site-packages" / "agent_dispatch"
        if os.name == "nt"
        else new_prefix / "lib" / "python3.12" / "site-packages" / "agent_dispatch"
    )
    new_pkg.mkdir(parents=True)
    shutil.copy2(src_pkg / "emitter_control_env.py", new_pkg / "emitter_control_env.py")
    shutil.copy2(src_pkg / "client_control.py", new_pkg / "client_control.py")
    new_cmd = supervisor_registration.build_command(
        pr_reg, python=str(new_py), materialize=lambda _k, _s: str(tmp_path / "new.emitter.json"),
    )
    launcher.launch(pr_reg, new_cmd)
    assert isinstance(launched[-1][1].get("env"), dict)
    assert launched[-1][1]["env"]["AGENT_DISPATCH_CONTROL_TOKEN_COMMAND"] == SENTINEL_CMD
    assert "--local" in launched[-1][0]

    # 6. Capable sibling slot with PYTHONPATH override fails closed (ambiguous import target).
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "override"))
    launcher.launch(pr_reg, new_cmd)
    assert launched[-1][1].get("env") is None
    assert "--local" not in launched[-1][0]
    monkeypatch.delenv("PYTHONPATH")


def test_linux_inet_diag_exact_lookup_uses_nocookie_and_avoids_proc_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_linux_established_peer_inodes sends INET_DIAG_NOCOOKIE (0xFFFFFFFF, 0xFFFFFFFF) in the
    inet_diag_req_v2 cookie words and matches the verified reply without scanning /proc/net/tcp."""
    import ipaddress
    import struct

    sent_packets: list[bytes] = []
    expected_inode = 987654
    peer_ip = ipaddress.IPv4Address("127.0.0.1")
    client_ip = ipaddress.IPv4Address("127.0.0.1")
    peer_port = 9847
    client_port = 51234
    sockid = struct.pack(
        ">HH16s16s",
        peer_port,
        client_port,
        peer_ip.packed.ljust(16, b"\x00"),
        client_ip.packed.ljust(16, b"\x00"),
    )

    class _FakeNetlinkSocket:
        def __enter__(self) -> _FakeNetlinkSocket:
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

        def settimeout(self, _t: float) -> None:
            pass

        def bind(self, _addr: Any) -> None:
            pass

        def send(self, data: bytes) -> int:
            sent_packets.append(data)
            return len(data)

        def recv(self, _bufsize: int) -> bytes:
            # Build a valid nlmsghdr (16 bytes) + inet_diag_msg (72 bytes) reply.
            msg = (
                struct.pack("=BBBB", socket.AF_INET, 1, 0, 0)
                + sockid
                + struct.pack("=III", 0, 111, 222)  # if, cookie[2]
                + struct.pack("=III", 0, 0, 0)      # expires, rqueue, wqueue
                + struct.pack("=II", 1000, expected_inode)  # uid, inode
            )
            hdr = struct.pack("=IHHII", 16 + len(msg), 20, 0, 1, 0)
            return hdr + msg

    monkeypatch.setattr(socket, "AF_NETLINK", 16, raising=False)
    monkeypatch.setattr(socket, "socket", lambda *_a, **_kw: _FakeNetlinkSocket())
    orig_read_text = Path.read_text

    def _forbid_proc_tcp(self: Path, *args: Any, **kwargs: Any) -> str:
        if str(self).startswith("/proc/net/tcp"):
            raise AssertionError("exact inet_diag lookup must not fall back to /proc/net/tcp*")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _forbid_proc_tcp)
    result = client_control._linux_established_peer_inodes("127.0.0.1", peer_port, "127.0.0.1", client_port)
    assert result == {expected_inode}
    assert len(sent_packets) == 1
    # nlmsghdr (16) + sdiag_family/proto/ext/pad/states (8) + sockid (36) + if/cookie[2] (12) = 72 bytes.
    assert len(sent_packets[0]) == 72
    if_idx, cookie0, cookie1 = struct.unpack_from("=III", sent_packets[0], 16 + 8 + 36)
    assert (if_idx, cookie0, cookie1) == (0, 0xFFFFFFFF, 0xFFFFFFFF)


def test_verified_peer_waits_briefly_for_delayed_accept_and_fails_closed_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-connect established-peer verification waits briefly within the connect deadline for
    a delayed accept() to attribute the socket, and closes without sending credentials if
    ownership never appears before the deadline."""
    import time

    # Sub-case 1: Delayed accept() -> retries on the SAME socket, succeeds once accepted!
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port = srv.getsockname()[1]
    allow_accept = threading.Event()
    accepted = threading.Event()
    received_chunks: list[bytes] = []

    def _delayed_server() -> None:
        if not allow_accept.wait(timeout=5.0):
            return
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        accepted.set()
        try:
            conn.settimeout(2.0)
            data = conn.recv(4096)
            received_chunks.append(data)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
        finally:
            conn.close()

    t = threading.Thread(target=_delayed_server, daemon=True)
    t.start()
    orig_verify = client_control._verify_established_peer
    attempts: list[bool] = []

    def _delayed_verify(stream: Any, **kw: Any) -> bool:
        if not accepted.is_set():
            ok = orig_verify(stream, **kw) if sys.platform.startswith("linux") else False
            attempts.append(ok)
            if not ok:
                allow_accept.set()
            return ok
        ok = orig_verify(stream, **kw)
        attempts.append(ok)
        return ok

    monkeypatch.setattr(client_control, "_verify_established_peer", _delayed_verify)
    transport = client_control._make_verified_local_transport(
        expected_host="127.0.0.1",
        expected_port=port,
        expected_pid=os.getpid(),
        verify_peer=lambda: True,
    )
    assert transport is not None
    try:
        with httpx.Client(transport=transport, timeout=httpx.Timeout(2.0, connect=1.0)) as hc:
            resp = hc.get(
                f"http://127.0.0.1:{port}/health",
                headers={"Authorization": "Bear" + "er sentinel-delayed-bearer"},
            )
            assert resp.status_code == 200
        assert len(attempts) >= 2 and attempts[0] is False and attempts[-1] is True
        assert any(b"sentinel-delayed-bearer" in c for c in received_chunks)
    finally:
        transport.close()
        allow_accept.set()
        srv.close()
        t.join(timeout=2.0)
        monkeypatch.setattr(client_control, "_verify_established_peer", orig_verify)

    # Sub-case 2: Ownership never appears before connect deadline -> closes without sending credentials!
    srv2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv2.bind(("127.0.0.1", 0))
    srv2.listen(4)
    port2 = srv2.getsockname()[1]
    monkeypatch.setattr(client_control, "_verify_established_peer", lambda *_a, **_kw: False)
    transport2 = client_control._make_verified_local_transport(
        expected_host="127.0.0.1",
        expected_port=port2,
        expected_pid=os.getpid(),
        verify_peer=lambda: True,
    )
    assert transport2 is not None
    try:
        started = time.monotonic()
        with httpx.Client(transport=transport2, timeout=httpx.Timeout(2.0, connect=0.15)) as hc2:
            with pytest.raises(httpx.ConnectError):
                hc2.get(
                    f"http://127.0.0.1:{port2}/health",
                    headers={"Authorization": "Bear" + "er sentinel-must-never-send"},
                )
        elapsed = time.monotonic() - started
        assert elapsed < 0.45, f"post-connect ownership wait exceeded connect deadline: {elapsed:.2f}s"
        # Drain the pending socket from kernel backlog and prove ZERO credential bytes were written.
        srv2.settimeout(0.2)
        try:
            conn2, _ = srv2.accept()
        except OSError:
            conn2 = None
        if conn2 is not None:
            try:
                conn2.settimeout(0.2)
                assert conn2.recv(4096) == b""
            finally:
                conn2.close()
    finally:
        transport2.close()
        srv2.close()
        monkeypatch.setattr(client_control, "_verify_established_peer", orig_verify)


@pytest.mark.skipif(
    sys.platform != "win32" and not sys.platform.startswith("linux"),
    reason="automatic supervisor-to-emitter forwarding requires Windows or Linux OS-backed listener verification",
)
def test_forwarded_control_command_full_emitter_tick_wiring_and_instance_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise SubprocessLauncher -> emitter serve argv -> emitter tick -> _client() -> relevance
    against a fixture-owned coordinator, verifying control-token attachment only for verified
    coordinator instances and withholding without invoking the resolver on takeover or fallback."""
    from zdd.diagnostics import process_start_time

    _write_service_env(
        tmp_path,
        f"AGENT_DISPATCH_CONTROL_TOKEN_COMMAND={SENTINEL_CMD}\n",
    )
    monkeypatch.setattr(install_paths, "install_dir", lambda: tmp_path)
    monkeypatch.setenv("AGENT_DISPATCH_HOME", str(tmp_path))
    for var in (
        "AGENT_DISPATCH_TOKEN",
        "AGENT_DISPATCH_CONTROL_TOKEN",
        "AGENT_DISPATCH_CONTROL_TOKEN_COMMAND",
        "AGENT_DISPATCH_URL",
        "AGENT_DISPATCH_ENDPOINT",
        "AGENT_DISPATCH_FAILOVER_MACHINE",
        "AGENT_DISPATCH_SHARED_URL",
        "AGENT_DISPATCH_ROUTING_DIR",
        "AGENT_DISPATCH_RUN_DIR",
        "AGENT_DISPATCH_WSL_WINDOWS_CLIENT",
        "AGENT_DISPATCH_TASK_AUTHORITY",
        install_paths.CONTROL_TOKEN_COMMAND_INSTALL_ROOT_ENV,
    ):
        monkeypatch.delenv(var, raising=False)

    launched: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_spawn(command: list[str], *, instance: Any, **kwargs: Any) -> Any:
        _ = instance
        launched.append((list(command), dict(kwargs)))
        return SimpleNamespace(pid=4242)

    monkeypatch.setattr(supervisor_registration, "spawn_instance", _fake_spawn)
    cmd_reg = _command_emitter_reg(with_relevance=True)
    spec_path = tmp_path / "cmd.emitter.json"
    spec_path.write_text(json.dumps(cmd_reg["spec"]), encoding="utf-8")
    serve_cmd = supervisor_registration.build_command(
        cmd_reg, python=sys.executable, materialize=lambda _k, _s: str(spec_path),
    )
    supervisor_registration.SubprocessLauncher(cwd=str(tmp_path)).launch(cmd_reg, serve_cmd)
    spawned_cmd, spawned_kw = launched[-1]
    child_env = spawned_kw["env"]
    assert isinstance(child_env, dict)

    # Propagate emitter serve CLI flags -> emitter tick CLI args via producers_cli._reexec_argv.
    parser = main_cli.build_parser()
    serve_args = parser.parse_args(spawned_cmd[spawned_cmd.index("agent_dispatch") + 1 :])
    tick_prefix = producers_cli._reexec_argv(serve_args)
    assert "--local" in tick_prefix
    tick_args = parser.parse_args([
        *tick_prefix[tick_prefix.index("agent_dispatch") + 1 :],
        "emitter", "tick", str(spec_path), "--holder", "sentinel-host",
        "--registration-id", cmd_reg["id"],
    ])

    # Fixture-owned loopback coordinator server matching current process identity.
    own_pid = os.getpid()
    own_birth = process_start_time(own_pid)
    assert own_birth
    seen_auth: list[tuple[str, str | None]] = []
    health_calls: list[int] = []
    active_entry: dict[str, Any] = {}

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def _send_json(self, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            path_only = self.path.split("?", 1)[0]
            if path_only == "/health":
                health_calls.append(1)
                self._send_json({
                    "status": "ok",
                    "version": "0.1.0",
                    "data_auth_required": False,
                    "task_relevance": {
                        "protocol": RELEVANCE_PROTOCOL,
                        "supported_versions": [1],
                        "registration_scopes": [RELEVANCE_SCOPE, RELEVANCE_EFFECTIVE_SCOPE],
                        "control_authority_configured": True,
                        "bounded_batches": True,
                    },
                    "slot": {
                        "role": "active",
                        "pid": own_pid,
                        "process_start_time": own_birth,
                        "active": active_entry,
                    },
                })
                return
            if path_only == f"{RELEVANCE_PATH}/snapshots":
                seen_auth.append((path_only, self.headers.get("Authorization")))
                self._send_json({
                    "protocol": RELEVANCE_PROTOCOL,
                    "version": 1,
                    "result": {
                        "items": [{
                            "task_id": "t-1",
                            "result": {
                                "task_id": "t-1",
                                "registration_id": cmd_reg["id"],
                                "source": "emitter",
                                "origin_ref": "cmd-emitter",
                                "status": "queued",
                                "closeout": False,
                                "held": False,
                                "generation": 1,
                                "revision": 1,
                                "registration_revision": 1,
                                "effective_revision": "rev-1",
                                "emitter_spec_revision": emitter_spec_revision(cmd_reg["spec"]),
                            },
                        }],
                    },
                })
                return
            self.send_error(404)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw.decode("utf-8"))
            path_only = self.path.split("?", 1)[0]
            seen_auth.append((path_only, self.headers.get("Authorization")))
            if path_only.startswith("/schedule-leases/") and path_only.endswith("/acquire"):
                self._send_json({"granted": True, "lease": {"holder": "sentinel-host"}})
            elif path_only == f"{RELEVANCE_PATH}/reports":
                self._send_json({
                    "protocol": RELEVANCE_PROTOCOL,
                    "version": 1,
                    "result": {
                        "items": [
                            {
                                "task_id": r["task_id"],
                                "request_id": r["request_id"],
                                "result": {
                                    "task_id": r["task_id"],
                                    "request_id": r["request_id"],
                                    "verdict": r["verdict"],
                                },
                            }
                            for r in data.get("reports", [])
                        ],
                    },
                })
            else:
                self.send_error(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        active_entry.update({
            "bind": "127.0.0.1",
            "port": port,
            "pid": own_pid,
            "version": "0.1.0",
            "process_start_time": own_birth,
        })
        (tmp_path / "active.json").write_text(
            json.dumps({"schema_version": 1, "active": active_entry}),
            encoding="utf-8",
        )
        monkeypatch.setattr(dispatch_config, "_windows_application_discovery", lambda: False)
        monkeypatch.setattr(dispatch_config, "client_url", lambda **_kw: pytest.fail("duplicate discovery probe"))

        resolver_calls: list[str] = []

        def _inert_token_runner(cmd: str) -> str:
            resolver_calls.append(cmd)
            return "sentinel-control-bearer"

        monkeypatch.setattr(dispatch_config, "run_token_command", _inert_token_runner)
        for key, val in child_env.items():
            monkeypatch.setenv(key, val)
        monkeypatch.setenv("AGENT_DISPATCH_PORT", str(port))

        def _tick_runner(cmd: list[str], **_kw: Any) -> Any:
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
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")

        emitter._append_receipts("cmd-emitter", [{"id": "t-1", "dedup_key": "dk-1", "status": "queued"}])

        # Case A: Verified coordinator instance with autostart enabled (ensure=True) and ambient
        # HTTP_PROXY set -> bypasses proxy, checks /health once on the verified connection, skips
        # redundant _ensure_local_coordinator, and attaches the control bearer on relevance!
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
        monkeypatch.delenv("AGENT_DISPATCH_NO_AUTOSTART", raising=False)
        ensure_calls: list[int] = []
        monkeypatch.setattr(main_cli, "_ensure_local_coordinator", lambda _a: ensure_calls.append(1))
        health_calls.clear()
        with main_cli._client(tick_args, ensure=True) as client:
            assert client._http._trust_env is False
            assert ensure_calls == []
            assert len(health_calls) == 1  # single bounded /health readiness check on verified transport
            emitter.run_tick(
                client,
                cmd_reg["spec"],
                holder="sentinel-host",
                registration_id=cmd_reg["id"],
                runner=_tick_runner,
            )
            relevance_auth = [auth for path, auth in seen_auth if path.startswith(RELEVANCE_PATH)]
            assert relevance_auth and all(auth == "Bearer sentinel-control-bearer" for auth in relevance_auth)
            # Simulated port-steal-and-restore during connect: listener check stays true, but established
            # 4-tuple peer check returns False -> MUST close socket and raise ConnectError before sending bearer!
            orig_estab = client_control._verify_established_peer
            monkeypatch.setattr(client_control, "_verify_established_peer", lambda *_a, **_kw: False)
            try:
                pool = getattr(getattr(client._http, "_transport", None), "_pool", None)
                if pool is not None:
                    for conn in list(getattr(pool, "_connections", [])):
                        conn.close()
                seen_auth.clear()
                with pytest.raises(httpx.ConnectError):
                    client._http.post(
                        f"{RELEVANCE_PATH}/reports",
                        json={"reports": []},
                        headers=client._control_headers(),
                    )
                assert seen_auth == []
            finally:
                monkeypatch.setattr(client_control, "_verify_established_peer", orig_estab)
            # Reconnect after route mutation must fail closed BEFORE sending any bearer bytes!
            seen_auth.clear()
            (tmp_path / "active.json").write_text(
                json.dumps({"schema_version": 1, "active": {**active_entry, "process_start_time": "rotated-birth"}}),
                encoding="utf-8",
            )
            pool = getattr(getattr(client._http, "_transport", None), "_pool", None)
            if pool is not None:
                for conn in list(getattr(pool, "_connections", [])):
                    conn.close()
            with pytest.raises(httpx.ConnectError):
                client._http.post(
                    f"{RELEVANCE_PATH}/reports",
                    json={"reports": []},
                    headers=client._control_headers(),
                )
            # Reconnect after corrupt active.json must also fail cleanly with ConnectError (never leak JSON error).
            (tmp_path / "active.json").write_text("{corrupt-on-reconnect", encoding="utf-8")
            with pytest.raises(httpx.ConnectError):
                client._http.post(
                    f"{RELEVANCE_PATH}/reports",
                    json={"reports": []},
                    headers=client._control_headers(),
                )
            assert seen_auth == []
        # Restore active.json for subsequent cases.
        (tmp_path / "active.json").write_text(
            json.dumps({"schema_version": 1, "active": active_entry}),
            encoding="utf-8",
        )
        assert resolver_calls == [SENTINEL_CMD]

        # Case A2: Owned listener that drips partial HTTP headers without finishing MUST time out
        # within the single recovery deadline, enter _ensure_local_coordinator(), and keep forwarding disabled!
        monkeypatch.delenv("HTTP_PROXY", raising=False)
        monkeypatch.delenv("ALL_PROXY", raising=False)
        import time

        hung_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        hung_sock.bind(("127.0.0.1", 0))
        hung_sock.listen(4)
        hung_port = hung_sock.getsockname()[1]
        stop_drip = threading.Event()

        def _drip_partial_headers() -> None:
            hung_sock.settimeout(0.2)
            conns: list[socket.socket] = []
            try:
                while not stop_drip.is_set():
                    try:
                        conn, _ = hung_sock.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    conns.append(conn)
                    try:
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n")
                    except OSError:
                        pass
            finally:
                for c in conns:
                    try:
                        c.close()
                    except OSError:
                        pass

        drip_thread = threading.Thread(target=_drip_partial_headers, daemon=True)
        drip_thread.start()
        try:
            hung_entry = {**active_entry, "port": hung_port}
            (tmp_path / "active.json").write_text(
                json.dumps({"schema_version": 1, "active": hung_entry}),
                encoding="utf-8",
            )
            hung_ensure: list[int] = []
            started = time.monotonic()
            res_hung = client_control.ensure_or_resolve_forwarded_target(
                argparse.Namespace(local=True, url=None, shared=False, token=None, control_token=None),
                ensure_local=lambda _a: hung_ensure.append(1),
            )
            elapsed = time.monotonic() - started
            assert hung_ensure == [1]
            assert res_hung is not None and res_hung[2] is None
            assert elapsed < 4.5, f"partial-header readiness check exceeded bounded budget: {elapsed:.2f}s"
        finally:
            stop_drip.set()
            hung_sock.close()
            drip_thread.join(timeout=2.0)
        (tmp_path / "active.json").write_text(
            json.dumps({"schema_version": 1, "active": active_entry}),
            encoding="utf-8",
        )

        # Case A3: Non-Linux POSIX (macOS/darwin) fails closed and withholds forwarded credentials.
        orig_platform = sys.platform
        monkeypatch.setattr(sys, "platform", "darwin")
        from zdd import routing as zdd_routing
        ep_obj = zdd_routing.Endpoint.from_dict(active_entry)
        assert ep_obj is not None
        assert client_control._verify_routing_instance(tmp_path, {"schema_version": 1, "active": active_entry}, ep_obj) is None
        monkeypatch.setattr(sys, "platform", orig_platform)

        # Case B: Unrelated process / mismatched birth on stale route port -> withheld without running resolver!
        resolver_calls.clear()
        seen_auth.clear()
        ensure_calls.clear()
        stale_entry = {**active_entry, "process_start_time": "mismatch-birth-token"}
        (tmp_path / "active.json").write_text(
            json.dumps({"schema_version": 1, "active": stale_entry}),
            encoding="utf-8",
        )
        with main_cli._client(tick_args, ensure=True) as client:
            assert ensure_calls == [1]  # unverified route triggers ensure + single rediscovery
            assert client._control_token_source is None
            emitter.run_tick(
                client,
                cmd_reg["spec"],
                holder="sentinel-host",
                registration_id=cmd_reg["id"],
                runner=_tick_runner,
            )
        assert resolver_calls == []
        relevance_auth_stale = [auth for path, auth in seen_auth if path.startswith(RELEVANCE_PATH)]
        assert relevance_auth_stale and all(auth is None for auth in relevance_auth_stale)

        # Case C: Corrupt active.json still preserves rendezvous fallback (with verified=False)!
        resolver_calls.clear()
        seen_auth.clear()
        ensure_calls.clear()
        (tmp_path / "active.json").write_text("{corrupt-json", encoding="utf-8")
        (tmp_path / "run").mkdir(exist_ok=True)
        (tmp_path / "run" / "endpoint.json").write_text(
            json.dumps({"endpoint": f"http://127.0.0.1:{port}", "pid": own_pid}),
            encoding="utf-8",
        )
        with main_cli._client(tick_args, ensure=True) as client:
            assert ensure_calls == [1]
            assert client._control_token_source is None
            assert str(client._http.base_url).rstrip("/") == f"http://127.0.0.1:{port}"
        assert resolver_calls == []
        (tmp_path / "run" / "endpoint.json").unlink()

        # Case D: Hostname bind in active.json pins the verified numeric URL on the HTTP client!
        resolver_calls.clear()
        ensure_calls.clear()
        host_entry = {**active_entry, "bind": "localhost"}
        (tmp_path / "active.json").write_text(
            json.dumps({"schema_version": 1, "active": host_entry}),
            encoding="utf-8",
        )
        with main_cli._client(tick_args, ensure=True) as client:
            if client._control_token_source is not None:
                assert "localhost" not in str(client._http.base_url)
                assert str(client._http.base_url).rstrip("/") in {
                    f"http://127.0.0.1:{port}", f"http://[::1]:{port}",
                }

        # Case E: Windows app CoordinatorStarting on pass 1 triggers ensure_local and retries!
        starting_calls: list[int] = []
        ensure_starting: list[int] = []

        def _flaky_selected_url(*_a: Any, **_kw: Any) -> str:
            starting_calls.append(1)
            if len(starting_calls) == 1:
                raise dispatch_config.CoordinatorStarting("starting")
            return f"http://127.0.0.1:{port}"

        monkeypatch.setattr(dispatch_config, "_windows_application_discovery", lambda: True)
        import agent_dispatch.windows_application_endpoint as wae
        monkeypatch.setattr(wae, "selected_url", _flaky_selected_url)
        res = client_control.ensure_or_resolve_forwarded_target(
            argparse.Namespace(local=True, url=None, shared=False, token=None, control_token=None),
            ensure_local=lambda _a: ensure_starting.append(1),
        )
        assert res is not None
        assert res[0] == f"http://127.0.0.1:{port}"
        assert res[1] is None
        assert res[2] is not None
        res[2].close()
        assert ensure_starting == [1]
        assert len(starting_calls) == 2
        monkeypatch.setattr(dispatch_config, "_windows_application_discovery", lambda: False)

        # Case F: Discovery falls back to default host:port (no active.json, no rendezvous) -> withheld!
        resolver_calls.clear()
        seen_auth.clear()
        ensure_calls.clear()
        (tmp_path / "active.json").unlink()
        with main_cli._client(tick_args, ensure=True) as client:
            assert ensure_calls == [1]
            assert client._control_token_source is None
        assert resolver_calls == []
    finally:
        server.shutdown()
        server.server_close()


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
