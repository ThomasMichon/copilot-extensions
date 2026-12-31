"""Exercise the real payload dispatcher with isolated, offline installers."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs, spawn_sync_in_kill_on_close_job

from .managed_command_fixture import (
    admission_support, packaged_command, prepare_application, prepared_python,
)

__all__ = ["packaged_command", "prepared_python"]

PLUGIN = Path(__file__).resolve().parents[1]
HOSTS = [
    host for name in ("powershell.exe", "pwsh.exe")
    if (host := shutil.which(name))
] if os.name == "nt" else []
FIRST_USE_CASES = (
    ("legacy", ("stamp",), "legacy-stamp-failure"),
    ("legacy", ("provision", ""), "legacy-retry-warm"),
    ("namespaced", ("cell-provision", ""), "namespaced-retry-warm"),
)


@pytest.mark.skipif(not HOSTS, reason="Windows PowerShell process boundary")
@pytest.mark.parametrize(
    ("host", "mode", "attempts"),
    [
        pytest.param(
            host, mode, attempts,
            id=f"{Path(host).stem}-{label}",
            marks=(
                pytest.mark.timeout(
                    60 if len(attempts) == 1 else 150
                )
                if Path(host).stem.lower() == "powershell"
                else pytest.mark.timeout(90) if len(attempts) > 1 else ()
            ),
        )
        for host in HOSTS
        for mode, attempts, label in FIRST_USE_CASES
    ],
)
def test_first_use_preserves_installer_output_and_exit_codes(
    tmp_path: Path, host: str, mode: str, attempts: tuple[str, ...],
    prepared_python: tuple[Path, Path, Path], packaged_command: Path,
    record_property: Callable[[str, object], None],
) -> None:
    is_ps5 = Path(host).stem.lower() == "powershell"
    timeout = (45 if len(attempts) == 1 else 60) if is_ps5 else (
        20 if len(attempts) == 1 else 30
    )
    budget = (45 if len(attempts) == 1 else 120) if is_ps5 else (
        25 if len(attempts) == 1 else 60
    )
    started = time.monotonic()
    deadline = started + budget

    def remaining() -> float:
        return max(0.0, min(timeout, deadline - time.monotonic()))

    home = tmp_path / "home with spaces"
    payload = tmp_path / "payload with spaces"
    scripts = payload / "scripts"
    context_scripts = scripts / "installation-context"
    context_scripts.mkdir(parents=True)
    admission_support(payload, packaged_command)
    shutil.copytree(
        packaged_command / "scripts/command-errors", scripts / "command-errors",
    )
    shutil.copy2(packaged_command / "scripts/command-errors.pyz", scripts / "command-errors.pyz")
    home.mkdir()
    runtime = home / (".agent-machines" if mode == "legacy" else "cell runtime")
    context = home / "cell context.json"
    dispatcher = scripts / "invoke-payload-runtime.ps1"
    shutil.copyfile(PLUGIN / "scripts" / dispatcher.name, dispatcher)
    (context_scripts / "installation-context.ps1").write_text(
        "[Console]::Out.WriteLine($env:FIXTURE_RESOLUTION)\nexit 0\n",
        encoding="utf-8",
    )
    (scripts / "resolve-runtime.ps1").write_text(
        "$AgentRtPy = $null\n"
        "if (Test-Path -LiteralPath (Join-Path $env:AGENT_RT_ROOT 'ready')) {\n"
        "    $AgentRtPy = $env:FIXTURE_PYTHON\n"
        "}\n",
        encoding="utf-8",
    )
    (scripts / "init.ps1").write_text(
        "param([string]$Action, [string]$Context, [string]$ExpectedMarketplaceId)\n"
        "$ErrorActionPreference = 'Stop'\n"
        "Add-Content -LiteralPath $env:FIXTURE_CALLS -Value $Action\n"
        "Remove-Item -LiteralPath $env:FIXTURE_PROGRESS_ACK -ErrorAction SilentlyContinue\n"
        "[Console]::Error.WriteLine('installer progress awaiting reader')\n"
        "$deadline = [DateTime]::UtcNow.AddSeconds(5)\n"
        "while (-not (Test-Path -LiteralPath $env:FIXTURE_PROGRESS_ACK)) {\n"
        "    if ([DateTime]::UtcNow -ge $deadline) { exit 91 }\n"
        "    Start-Sleep -Milliseconds 20\n"
        "}\n"
        "Write-Progress -Activity 'Preparing runtime' -Status 'First use'\n"
        # Simulate CLIXML mixed with native text; exceed pipe capacity on both streams.
        "[Console]::Error.WriteLine('#< CLIXML')\n"
        "foreach ($i in 1..220) {\n"
        "    [Console]::Error.WriteLine(\"stderr $i \" + ('x' * 1024))\n"
        "    [Console]::Out.WriteLine(\"stdout $i \" + ('x' * 1024))\n"
        "}\n"
        "[Console]::Error.WriteLine(\"native stderr: $Action\")\n"
        "[Console]::Out.WriteLine(\"installer stdout: $Action\")\n"
        "[Console]::Error.WriteLine('stderr caf' + [char]0xE9)\n"
        "[Console]::Out.WriteLine('stdout caf' + [char]0xE9)\n"
        "if ($Action -eq 'cell-provision' -and (\n"
        "    $Context -cne $env:FIXTURE_CONTEXT -or\n"
        "    $ExpectedMarketplaceId -cne 'example--0123456789abcdef'\n"
        ")) { exit 89 }\n"
        "if ($Action -eq $env:FIXTURE_FAIL_ACTION) {\n"
        "    [Console]::Error.Write('final diagnostic without newline')\n"
        "    exit 37\n"
        "}\n"
        "if ($Action -eq 'stamp') {\n"
        "    Set-Content -LiteralPath (Join-Path $env:AGENT_RT_ROOT 'payload-dir') "
        "-Value $env:AGENT_MACHINES_PAYLOAD_ROOT\n"
        "} else {\n"
        "    New-Item -ItemType Directory -Path $env:AGENT_RT_ROOT -Force | Out-Null\n"
        "    Set-Content -LiteralPath (Join-Path $env:AGENT_RT_ROOT 'ready') -Value ready\n"
        "}\n"
        "exit 0\n",
        encoding="utf-8",
    )
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    calls = tmp_path / "calls"
    env = os.environ.copy()
    for key in (
        "COPILOT_EXTENSIONS_CONTEXT", "AGENT_MACHINES_NO_SELFPROVISION",
        "COPILOT_AGENT_SESSION_ID", "AGENT_WORKTREES_OWNER_REF",
    ):
        env.pop(key, None)
    env.update({
        "HOME": str(home), "USERPROFILE": str(home),
        "TEMP": str(temporary), "TMP": str(temporary),
        "AGENT_MACHINES_PAYLOAD_ROOT": str(payload),
        "FIXTURE_RESOLUTION": json.dumps({
            "status": "ready", "reason": (
                "policy-default-false" if mode == "legacy" else "namespaced-active"
            ),
            "actualMode": mode, "desiredMode": mode,
            "runtimeRoot": str(runtime), "context": str(context),
            "marketplaceId": "example--0123456789abcdef",
        }),
        "FIXTURE_CONTEXT": str(context), "FIXTURE_CALLS": str(calls),
        "FIXTURE_PROGRESS_ACK": str(tmp_path / "progress-ack"),
    })
    uv, application, store = prepared_python
    env.update(
        UV_PYTHON_INSTALL_DIR=str(store), UV_OFFLINE="1", UV_NO_CONFIG="1",
        UV_PYTHON_DOWNLOADS="never", UV_CACHE_DIR=str(tmp_path / "uv-cache"),
    )
    application_root = tmp_path / "prepared application"
    python = prepare_application(uv, application, application_root, env)
    (application_root / "Lib/site-packages/agent_machines.py").write_text(
        "import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8",
    )
    env["FIXTURE_PYTHON"] = str(python)
    launcher = tmp_path / "launch.ps1"
    launcher.write_text(
        "$previousEncoding = [Console]::OutputEncoding\n"
        "try {\n"
        "    [Console]::OutputEncoding = [Text.Encoding]::GetEncoding(437)\n"
        f"    & '{str(dispatcher).replace(chr(39), chr(39) * 2)}' @args\n"
        "    exit $LASTEXITCODE\n"
        "} finally {\n"
        "    [Console]::OutputEncoding = $previousEncoding\n"
        "}\n",
        encoding="utf-8",
    )
    command = [
        host, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(launcher), "version", "argument with spaces",
    ]
    actions = ["stamp", "provision"] if mode == "legacy" else ["cell-provision"]
    setup_elapsed = time.monotonic() - started

    for attempt_index, fail_action in enumerate(attempts, start=1):
        calls.unlink(missing_ok=True)
        env["FIXTURE_FAIL_ACTION"] = fail_action
        stderr_lines: list[str] = []
        attempt_started = time.monotonic()
        timing = {
            "setup_elapsed": setup_elapsed,
            "attempt_started_elapsed": attempt_started - started,
        }
        process, job = spawn_sync_in_kill_on_close_job(
            command, env=env, cwd=tmp_path, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, encoding="cp437",
            require_job=True, allow_breakaway=False, **no_window_kwargs(),
        )
        timing["spawn_elapsed"] = time.monotonic() - attempt_started
        timing["wait_budget"] = remaining()
        reader = None
        try:
            def read_progress() -> None:
                assert process.stderr is not None
                phase = 0
                for line in process.stderr:
                    stderr_lines.append(line)
                    elapsed = time.monotonic() - attempt_started
                    timing.setdefault("first_output", elapsed)
                    timing["last_output"] = elapsed
                    if "installer progress awaiting reader" in line:
                        phase += 1
                        timing[f"installer_{phase}_progress"] = elapsed
                        Path(env["FIXTURE_PROGRESS_ACK"]).touch()
                    if line.startswith(("native stderr:", "installer stdout:")):
                        stream = "stderr" if line.startswith("native stderr:") else "stdout"
                        timing[f"installer_{phase}_{stream}_complete"] = elapsed
                    elif line.startswith(("stdout 1 ", "stderr 1 ")):
                        timing[f"installer_{phase}_{line.split()[0]}_first"] = elapsed
                    elif line.startswith(("stdout 110 ", "stderr 110 ")):
                        timing[f"installer_{phase}_{line.split()[0]}_midpoint"] = elapsed
                    elif line.startswith(("stdout 220 ", "stderr 220 ")):
                        timing[f"installer_{phase}_{line.split()[0]}_last"] = elapsed

            reader = threading.Thread(target=read_progress, daemon=True)
            reader.start()
            try:
                process.wait(timeout=remaining())
            except subprocess.TimeoutExpired as error:
                observed = calls.read_text(encoding="utf-8-sig") if calls.is_file() else ""
                raise AssertionError(
                    f"first-use timeout: action={fail_action!r}; calls={observed!r}; "
                    f"ack={Path(env['FIXTURE_PROGRESS_ACK']).exists()}; "
                    f"lines={len(stderr_lines)}; "
                    f"timing={json.dumps(timing.copy(), sort_keys=True)}; "
                    f"total_elapsed={time.monotonic() - started:.3f}; "
                    f"tail={[line[:160] for line in stderr_lines[-2:]]}"
                ) from error
            finally:
                assert job is not None
                job.close()
                process.wait(timeout=5)
                reader.join(timeout=5)
            assert not reader.is_alive()
            assert process.stdout is not None
            result = subprocess.CompletedProcess(
                command, process.returncode, process.stdout.read(), "".join(stderr_lines),
            )
        finally:
            assert job is not None
            job.close()
            process.wait(timeout=5)
            if reader is not None:
                reader.join(timeout=5)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            timing["attempt_elapsed"] = time.monotonic() - attempt_started
            record_property(
                f"first_use_attempt_{attempt_index}_timing",
                json.dumps(timing, sort_keys=True),
            )
        assert result.returncode == (37 if fail_action else 0), result.stderr
        assert "ProcessStreamReader_CliXmlError" not in result.stderr
        expected = actions[:actions.index(fail_action) + 1] if fail_action else actions
        assert calls.read_text(encoding="utf-8-sig").splitlines() == expected
        for action in expected:
            assert f"native stderr: {action}" in result.stderr
            assert f"installer stdout: {action}" in result.stderr
        for stream_name in ("stdout", "stderr"):
            for index in range(1, 221):
                assert result.stderr.count(f"{stream_name} {index} " + "x" * 1024) == len(expected)
        assert "stderr caf\u00e9" in result.stderr
        assert "stdout caf\u00e9" in result.stderr
        assert len(result.stderr.splitlines()) == 2 + 446 * len(expected) + bool(fail_action)
        assert list(temporary.iterdir()) == []
        if fail_action:
            assert result.stdout == ""
            assert result.stderr.endswith("final diagnostic without newline")
            assert not (runtime / "ready").exists()
            records = [
                json.loads(line) for line in
                (home / ".copilot-extensions/logs/diagnostics/commands/command-errors.jsonl")
                .read_text(encoding="utf-8").splitlines()
            ]
            assert any(
                row["schema"] == "command-error.v1"
                and row["command"] == "agent-machines"
                and row["source"] == "agent-machines-runtime-gate"
                and row["code"] == "bootstrap-failed"
                and row["exit_code"] == 37
                for row in records
            )
        else:
            assert json.loads(result.stdout) == ["version", "argument with spaces"]

    if attempts[-1] == "":
        calls.unlink()
        warm_started = time.monotonic()
        process, job = spawn_sync_in_kill_on_close_job(
            command, env=env, cwd=tmp_path, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="cp437",
            require_job=True, allow_breakaway=False, **no_window_kwargs(),
        )
        try:
            stdout, stderr = process.communicate(timeout=remaining())
            warm = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
        finally:
            assert job is not None
            job.close()
            process.wait(timeout=5)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    stream.close()
            record_property("warm_elapsed", time.monotonic() - warm_started)
            record_property("total_elapsed", time.monotonic() - started)
        assert warm.returncode == 0, warm.stderr
        assert json.loads(warm.stdout) == ["version", "argument with spaces"]
        assert not calls.exists()
