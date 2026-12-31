"""Unit tests for native shell/PowerShell remote SSH attachment wrappers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs

from machine_transport import MachineEntry, SSHEnvironment, normalize_machine_entries

from worktree_manager import (
    engine_client,
    launch_observations,
    machine_roster,
    relocated_launch,
    remote_terminal_launch,
    terminal_bridge,
)

_BIN = Path(__file__).resolve().parents[1] / "bin"


def test_remote_terminal_launch_plan_derives_origin_from_real_machine_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = normalize_machine_entries({
        "host-a-wsl": MachineEntry(
            key="host-a-wsl",
            display_name="Host A WSL",
            environment="WSL",
            execution_platform="wsl",
            physical_host="host-a",
            ssh_environments=[SSHEnvironment(name="wsl", alias="host-a-wsl", shell="bash")],
            ssh_ready=True,
        ),
        "node-b": MachineEntry(
            key="node-b",
            display_name="Node B",
            environment="Linux",
            ssh_environments=[SSHEnvironment(name="native", alias="node-b", shell="bash")],
            ssh_ready=True,
        ),
    })
    monkeypatch.setattr(machine_roster, "selected_entries", lambda _project: entries)

    resumed_wsl = remote_terminal_launch.plan(
        "demo", "host-a", "wsl",
        worktree_id="tinkling-staple-3024", new=False, base=False,
        bare_resume=False, no_mux=False, seed=None,
    )
    assert resumed_wsl["target_machine"] == "host-a"
    assert resumed_wsl["target_env"] == "wsl"
    assert resumed_wsl["origin_env_id"] == "host-a:wsl"
    assert resumed_wsl["tab_title"] == "tinkling-staple-3024 [host-a/WSL]"

    # Origin must match terminal_bridge.pane_matches_entry for the corresponding mirrored entry.
    assert terminal_bridge.pane_matches_entry(
        {"worktree_id": "tinkling-staple-3024", "origin_env_id": resumed_wsl["origin_env_id"]},
        {"worktree_id": "tinkling-staple-3024", "origin_env_id": "host-a:wsl"},
    )

    legacy_linux = remote_terminal_launch.plan(
        "demo", "node-b", None,
        worktree_id="calm-otter-1a2b", new=False, base=False,
        bare_resume=False, no_mux=False, seed=None,
    )
    assert legacy_linux["target_machine"] == "node-b"
    assert legacy_linux["target_env"] == "linux"
    assert legacy_linux["origin_env_id"] == "node-b:linux"
    assert legacy_linux["tab_title"] == "calm-otter-1a2b [node-b/lin]"

    created = remote_terminal_launch.plan(
        "demo", "host-a", "wsl",
        worktree_id=None, new=True, base=False,
        bare_resume=False, no_mux=False, seed=None,
    )
    assert created["origin_env_id"] == "host-a:wsl"
    assert created["tab_title"] == ""


def test_dispatch_remote_launch_routes_new_and_base_plans_through_native_wrapper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import __main__ as main_mod
    from worktree_manager import launcher, terminal_launch

    new_plan = engine_client.LaunchPlan(
        action="remote",
        worktree_id=None,
        work_dir="",
        status_path="",
        cmd=[],
        env={},
        post_exit=False,
        no_mux=False,
        exit_code=0,
        seed_claimed=False,
        raw={
            "ssh_alias": "host-a-wsl",
            "remote_command": "bash -lc 'demo --new'",
            "target_machine": "host-a",
            "target_env": "wsl",
            "origin_env_id": "host-a:wsl",
            "tab_title": "",
        },
    )
    script_ps1 = tmp_path / "launch-session.ps1"
    script_ps1.write_text("# stub\n", encoding="utf-8")
    prepared: list[tuple[Path, list[str], str | None]] = []

    def _record_prepare(script: Path, arguments: list[str], attempt_id: str | None) -> bool:
        prepared.append((script, list(arguments), attempt_id))
        return True

    fallback_called: list[bool] = []

    def _record_fallback(*_a: object, **_kw: object) -> int:
        fallback_called.append(True)
        return 99

    monkeypatch.setattr(main_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(main_mod, "_relocated_launch_script", lambda: script_ps1)
    monkeypatch.setattr(terminal_launch, "available", lambda: True)
    monkeypatch.setattr(terminal_launch, "prepare", _record_prepare)
    monkeypatch.setattr(launcher, "launch", _record_fallback)

    rc = relocated_launch.dispatch_remote_launch(new_plan, attempt_id="att-new", want_mux=True)
    assert rc == 0
    assert fallback_called == []
    assert len(prepared) == 1
    assert prepared[0][2] == "att-new"
    assert "--worktree-id" not in prepared[0][1]
    assert prepared[0][1][0] == "--remote-attach"


def test_dispatch_venue_launch_threads_attempt_id_without_premature_return_on_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import __main__ as main_mod
    from worktree_manager import terminal_launch

    script_ps1 = tmp_path / "launch-session.ps1"
    script_ps1.write_text("# stub\n", encoding="utf-8")
    prepared: list[tuple[Path, list[str], str | None]] = []
    observed: list[tuple[str | None, str]] = []

    def _record_prepare(script: Path, arguments: list[str], attempt_id: str | None) -> bool:
        prepared.append((script, list(arguments), attempt_id))
        return True

    monkeypatch.setattr(shutil, "which", lambda name: f"C:/bin/{name}.cmd")
    monkeypatch.setattr(main_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(main_mod, "_relocated_launch_script", lambda: script_ps1)
    monkeypatch.setattr(terminal_launch, "available", lambda: True)
    monkeypatch.setattr(terminal_launch, "prepare", _record_prepare)
    monkeypatch.setattr(
        launch_observations,
        "observe",
        lambda attempt_id, phase, **_kw: observed.append((attempt_id, phase)),
    )

    rc = relocated_launch.dispatch_venue_launch("agent-codespaces", "my-cs-1", attempt_id="att-venue")
    assert rc == 0
    assert len(prepared) == 1
    assert prepared[0][2] == "att-venue"
    assert ("att-venue", "launcher-returned") not in observed


def test_relocated_remote_launch_hands_off_to_shell_without_holding_python_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import __main__ as main_mod
    from worktree_manager import terminal_launch

    plan = engine_client.LaunchPlan(
        action="remote",
        worktree_id="tinkling-staple-3024",
        work_dir="",
        status_path="",
        cmd=[],
        env={},
        post_exit=False,
        no_mux=False,
        exit_code=0,
        seed_claimed=False,
        raw={
            "ssh_alias": "host-a-wsl",
            "remote_command": "bash -lc 'demo --worktree-id tinkling-staple-3024'",
            "target_machine": "host-a",
            "target_env": "wsl",
            "origin_env_id": "host-a:wsl",
            "tab_title": "[host-a/WSL] tinkling-staple-3024",
        },
    )

    # Windows: delegates via terminal_launch.prepare so Python exits immediately.
    prepared: list[tuple[Path, list[str], str | None]] = []

    def _record_prepare(script: Path, arguments: list[str], attempt_id: str | None) -> bool:
        prepared.append((script, list(arguments), attempt_id))
        return True

    monkeypatch.setattr(main_mod, "_is_windows", lambda: True)
    monkeypatch.setattr(terminal_launch, "prepare", _record_prepare)
    script_ps1 = tmp_path / "launch-session.ps1"
    script_ps1.write_text("# stub\n", encoding="utf-8")
    rc = relocated_launch._run_relocated_remote_launch(plan, script_ps1, attempt_id="att-1")
    assert rc == 0
    assert len(prepared) == 1
    _, ps_args, _ = prepared[0]
    assert ps_args[:3] == ["--remote-attach", "--worktree-id", "tinkling-staple-3024"]
    assert "--" in ps_args
    assert ps_args[ps_args.index("--") + 1 :] == [
        "ssh", "-t", "-o", "ConnectTimeout=10", "host-a-wsl",
        "bash -lc 'demo --worktree-id tinkling-staple-3024'",
    ]

    # POSIX: replaces Python via os.execvp("bash", ...).
    exec_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(main_mod, "_is_windows", lambda: False)
    monkeypatch.setattr(os, "execvp", lambda file, argv: exec_calls.append((file, list(argv))))
    script_sh = tmp_path / "launch-session.sh"
    script_sh.write_text("#!/bin/sh\n", encoding="utf-8")
    relocated_launch._run_relocated_remote_launch(plan, script_sh, attempt_id=None)
    assert len(exec_calls) == 1
    assert exec_calls[0][0] == "bash"
    assert exec_calls[0][1][1] == str(script_sh)
    assert "--remote-attach" in exec_calls[0][1]

    # Venue targets (agent-codespaces / agent-containers) share the exact same shell wrapper.
    exec_calls.clear()
    relocated_launch._run_relocated_venue_launch(
        "agent-codespaces", "my-cs-1", "/usr/local/bin/agent-codespaces", script_sh,
    )
    assert len(exec_calls) == 1
    venue_argv = exec_calls[0][1]
    assert venue_argv[venue_argv.index("--") + 1 :] == ["/usr/local/bin/agent-codespaces", "copilot", "my-cs-1"]
    assert "--origin-env-id" in venue_argv
    assert "agent-codespaces:my-cs-1" in venue_argv


def test_native_remote_attach_wrapper_registers_runs_and_releases_preserving_exit_code(
    tmp_path: Path,
) -> None:
    log_file = tmp_path / "events.jsonl"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()

    if os.name == "nt":
        pwsh = shutil.which("pwsh") or shutil.which("pwsh.exe")
        if not pwsh:
            pytest.skip("pwsh unavailable")
        # Create a fake agent-worktrees.cmd that records register/release calls.
        (fake_bin / "agent-worktrees.cmd").write_text(
            f'@"{sys.executable}" -c "import json,pathlib,sys; '
            f'p=pathlib.Path(sys.argv[1]); '
            f'p.open(\'a\',encoding=\'utf-8\').write(json.dumps(sys.argv[2:])+\'\\n\')" '
            f'"{log_file}" %*\r\n',
            encoding="utf-8",
        )
        cmd = [
            pwsh, "-NoProfile", "-NoLogo", "-File", str(_BIN / "launch-session.ps1"),
            "--remote-attach",
            "--worktree-id", "tinkling-staple-3024",
            "--origin-env-id", "host-a:wsl",
            "--machine", "host-a",
            "--env", "wsl",
            "--tab-title", "[host-a/WSL] tinkling-staple-3024",
            "--",
            sys.executable, "-c",
            f"import json,pathlib; print('line-one'); print('line-two'); pathlib.Path({str(log_file)!r}).open('a',encoding='utf-8').write(json.dumps(['ssh-ran'])+'\\n'); raise SystemExit(7)",
        ]
    else:
        bash = shutil.which("bash")
        if not bash:
            pytest.skip("bash unavailable")
        aw_stub = fake_bin / "agent-worktrees"
        aw_stub.write_text(
            f"#!{sys.executable}\n"
            f"import json, pathlib, sys\n"
            f"pathlib.Path({str(log_file)!r}).open('a', encoding='utf-8').write(json.dumps(sys.argv[1:]) + '\\n')\n",
            encoding="utf-8",
        )
        aw_stub.chmod(0o755)
        cmd = [
            bash, str(_BIN / "launch-session.sh"),
            "--remote-attach",
            "--worktree-id", "tinkling-staple-3024",
            "--origin-env-id", "host-a:wsl",
            "--machine", "host-a",
            "--env", "wsl",
            "--tab-title", "[host-a/WSL] tinkling-staple-3024",
            "--",
            sys.executable, "-c",
            f"import json,pathlib; print('line-one'); print('line-two'); pathlib.Path({str(log_file)!r}).open('a',encoding='utf-8').write(json.dumps(['ssh-ran'])+'\\n'); raise SystemExit(7)",
        ]

    env = dict(os.environ)
    env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
    proc = subprocess.run(
        cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30,
        **no_window_kwargs(),
    )
    assert proc.returncode == 7, proc.stdout + proc.stderr
    assert proc.stdout.splitlines() == ["line-one", "line-two"], proc.stdout + proc.stderr
    events = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 3, events
    assert "attach-register" in events[0]
    assert "tinkling-staple-3024" in events[0]
    assert events[1] == ["ssh-ran"]
    assert "attach-release" in events[2]
    reg_id = events[0][events[0].index("--attachment-id") + 1]
    rel_id = events[2][events[2].index("--attachment-id") + 1]
    assert reg_id == rel_id
    ps1_text = (_BIN / "launch-session.ps1").read_text(encoding="utf-8")
    assert "= Invoke-RemoteAttachWithLease" not in ps1_text
