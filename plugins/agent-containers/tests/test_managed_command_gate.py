"""Real prepared UV admission before Containers foreground commands."""
from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time
from typing import cast

import pytest

_fixture = import_module(
    ".managed_command_fixture", __package__,
) if __package__ else import_module("managed_command_fixture")
HEADLESS = cast(int, _fixture.HEADLESS)
PLUGIN = cast(Path, _fixture.PLUGIN)
REPO = cast(Path, _fixture.REPO)
isolate_context = cast(Callable[[Path], None], _fixture.isolate_context)
prepare_application = cast(
    Callable[[Path, Path, Path, dict[str, str]], Path], _fixture.prepare_application,
)
snapshot = cast(Callable[[Path], dict[str, str]], _fixture.snapshot)
packaged_command = _fixture.packaged_command
prepared_python = _fixture.prepared_python

SCENARIOS = (
    "current", "lkg", "newest", "namespaced", "readiness", "contract",
    "missing-uv", "missing-provider", "missing-capture",
    "old-evidence", "unsafe-evidence", "zero-report", "pipeline", "signal",
)


@pytest.mark.parametrize("host", ["bash", "pwsh", "powershell"])
@pytest.mark.parametrize("scenario", SCENARIOS)
@pytest.mark.parametrize("materialized", [False, True], ids=["raw", "materialized"])
def test_ready_command_admits_exact_prepared_application(
    tmp_path: Path, host: str, materialized: bool, scenario: str,
    prepared_python: tuple[Path, Path, Path, Path], packaged_command: Path,
    record_property: Callable[[str, object], None],
) -> None:
    if (host == "bash" and os.name == "nt") or (host == "powershell" and os.name != "nt"):
        pytest.skip("This control requires the addressed native shell")
    if scenario == "signal" and (host != "bash" or os.name == "nt"):
        pytest.skip("This control requires native POSIX signal disposition")
    shell = shutil.which(host)
    if not shell:
        pytest.skip(f"{host} unavailable")
    uv, bootstrap, application, store = prepared_python
    assert bootstrap != application
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    legacy = home / ".agent-containers"
    root = tmp_path / "selected application's \u03bb root" if scenario == "namespaced" else legacy
    payload = tmp_path / "source/plugins/agent-containers"
    shutil.copytree(packaged_command, payload)
    scripts = payload / "scripts"
    isolate_context(payload)
    suffix = "sh" if host == "bash" else "ps1"
    if materialized:
        previous = sys.path[:]
        try:
            sys.path.insert(0, str(REPO / "tools"))
            owner = runpy.run_path(str(REPO / "tools/materialize_installer_engine.py"))
            for source, target in owner["derived_file_pairs"](
                REPO, payload.parents[1], copied_consumer=(PLUGIN, payload),
            ):
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
        finally:
            sys.path[:] = previous
    else:
        capture = payload.parents[1] / "libs/agent-procutil/src/agent_procutil/native_capture.sh"
        capture.parent.mkdir(parents=True)
        shutil.copy2(REPO / "libs/agent-procutil/src/agent_procutil/native_capture.sh", capture)
        (scripts / "native_capture.sh").unlink(missing_ok=True)
    provider = scripts / "_bootstrap_python" / f"bootstrap-uv.{suffix}"
    invocation = '    exec "$@"\n' if host == "bash" else "    $result = & $InvokeCaptured @options\n"
    observation = (
        '    printf "%s\\n" "${*:2}" >> "$CONTAINERS_UV_LOG"\n' if host == "bash" else
        '    [IO.File]::AppendAllText($env:CONTAINERS_UV_LOG, ($Arguments -join " ") + "`n")\n'
    )
    original = provider.read_text(encoding="utf-8")
    assert original.count(invocation) == 1
    provider.write_text(original.replace(invocation, observation + invocation), encoding="utf-8")
    tools = tmp_path / "private tools"
    tools.mkdir()
    if os.name != "nt":
        for name in ("bash", "dirname", "awk", "tr", "sed", "date", "sort", "find",
                     "mktemp", "mkfifo", "sleep", "rm", "rmdir", "mkdir", "cat",
                     "grep", "cut", "flock", "ln", "readlink", "cksum"):
            executable = shutil.which(name)
            if name == "flock" and sys.platform == "darwin":
                continue
            assert executable, name
            (tools / name).symlink_to(executable)
    for name in ("python", "python3", "py", "agent-containers"):
        poison = tools / (name + ".cmd" if os.name == "nt" else name)
        poison.write_text(
            '@echo off\n> "%AMBIENT_MARKER%" echo called\nexit /b 91\n' if os.name == "nt" else
            '#!/bin/sh\nprintf called > "$AMBIENT_MARKER"\nexit 91\n', encoding="utf-8",
        )
        poison.chmod(0o700)
    if scenario != "missing-uv":
        shutil.copy2(uv, tools / uv.name)
    env = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home), "PATH": str(tools),
        "UV_PYTHON_INSTALL_DIR": str(store), "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "UV_OFFLINE": "1", "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never",
    }
    for name in list(env):
        if name.startswith(("AGENT_CONTAINERS_", "AGENT_RT_", "CONTAINERS_", "COPILOT_EXTENSIONS_",
                            "UPDATE_DRIVER_")) or name in ("BASH_ENV", "ENV", "COPILOT_PLUGIN_ROOT"):
            env.pop(name)
    slot = root / "versions/1.2.3"
    python = prepare_application(uv, application, slot, env)
    if scenario != "newest":
        (root / ("last-known-good" if scenario == "lkg" else "current-version")).write_text(
            "1.2.3\n", encoding="utf-8",
        )
    if scenario == "lkg":
        (root / "current-version").write_text("incomplete\n", encoding="utf-8")
    context = tmp_path / "home/contexts/a/b/c/d/e" if scenario == "namespaced" else None
    decision = {
        "status": "ready", "reason": "namespaced-active",
        "actualMode": "namespaced" if context else "legacy",
        "desiredMode": "namespaced" if context else "legacy",
        "legacy": {"root": str(root)}, "runtimeRoot": str(root),
        "context": str(context) if context else "", "installGeneration": 7,
    }
    uv_log, proof, calls = tmp_path / "uv-calls", tmp_path / "application.json", tmp_path / "context-calls"
    missing = scenario.startswith("missing-")
    env.update(
        AGENT_CONTAINERS_HOME=str(legacy), AGENT_CONTAINERS_PAYLOAD_ROOT=str(payload),
        CONTAINERS_TEST_STATUS=json.dumps(decision), APPLICATION_PROOF=str(proof),
        CONTAINERS_TEST_VALIDATED=json.dumps({"generation": 7, "pluginRoot": str(root)}),
        CONTAINERS_CONTEXT_CALLS=str(calls), CONTAINERS_UV_LOG=str(uv_log),
        AMBIENT_MARKER=str(tmp_path / "ambient-ran"), AGENT_CONTAINERS_NO_SELFPROVISION="1",
        UV_PYTHON="unrelated-python", UV_NO_MANAGED_PYTHON="1",
        UV_CONFIG_FILE="missing-relative.toml", UV_NO_CONFIG="false",
        VIRTUAL_ENV="unrelated", CONDA_PREFIX="unrelated", PYTHONPATH="unrelated", PYTHONHOME="unrelated",
        PYTHONDONTWRITEBYTECODE="1",
    )
    if context:
        env["COPILOT_EXTENSIONS_CONTEXT"] = str(context)
    env["APPLICATION_RESULT"] = "0" if scenario == "zero-report" else "37"
    env["APPLICATION_SIGNAL"] = "1" if scenario == "signal" else "0"
    env.pop("APPLICATION_PID_PROOF", None)
    if scenario == "old-evidence":
        (scripts / "command-errors.pyz").rename(scripts / "command-errors.unavailable")
    elif scenario == "unsafe-evidence":
        directory = home / ".copilot-extensions/logs/diagnostics/commands"
        directory.parent.mkdir(parents=True, mode=0o700)
        directory.write_text("private-storage-canary", encoding="utf-8")
    if missing and host != "bash":
        # Isolate application admission from the independently declared helper.
        env["COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON"] = str(bootstrap)
    if scenario == "missing-provider":
        provider.rename(provider.with_suffix(".unavailable"))
    elif scenario == "missing-capture":
        capture = (
            scripts / "native_capture.sh" if materialized else
            payload.parents[1] / "libs/agent-procutil/src/agent_procutil/native_capture.sh"
        ) if host == "bash" else scripts / "_bootstrap_python" / (
            "bootstrap-capture.ps1" if os.name == "nt" else "versioned_runtime_native.ps1"
        )
        capture.rename(capture.with_suffix(".unavailable"))
    arguments = {
        "readiness": ["installer-readiness"],
        "contract": ["invocation-contract", "--json"],
    }.get(scenario, ["list", "space value", 'quote"value', "", "end\\", "\u03bb", "2026-01-02T03:04:05Z"])
    object_pipeline = scenario == "pipeline" and host != "bash"
    native_input = "" if object_pipeline else "foreground input\n"
    expected_input = (
        "object-pipeline-canary-1\nobject-pipeline-canary-2\n"
        if object_pipeline else native_input
    )
    command = [shell, str(payload / "bin/agent-containers"), *arguments]
    if host == "bash" and scenario in {"current", "signal"}:
        env["APPLICATION_PID_PROOF"] = str(tmp_path / "application-pid")
        env["GATE_PID_PROOF"] = str(tmp_path / "gate-pid")
        command = [
            shell, "-c", 'printf "%s" "$$" > "$GATE_PID_PROOF"\nexec "$@"',
            "containers-exec-identity", *command,
        ]
    descriptors = tmp_path / "inherited-fds"
    if host == "bash" and scenario == "current":
        env["INHERITED_FD_TARGET"] = str(descriptors)
        command = [
            shell, "-c",
            'exec 5>>"$INHERITED_FD_TARGET" 6>>"$INHERITED_FD_TARGET" '
            '7>>"$INHERITED_FD_TARGET" 8>>"$INHERITED_FD_TARGET" 9>>"$INHERITED_FD_TARGET"\n'
            '"$@"\ncode=$?\n'
            "for fd in 5 6 7 8 9; do printf 'caller-fd-%s\\n' \"$fd\" >&\"$fd\"; done\n"
            'exit "$code"\n', "containers-inherited-descriptors", *command,
        ]
    elif host != "bash":
        harness = tmp_path / "invoke.ps1"
        entry = payload / "bin/agent-containers.ps1"
        if object_pipeline:
            declaration = json.loads((payload / "payload-invocation.json").read_text(encoding="utf-8"))
            entry = payload / declaration["payloadDispatcher"]["windows"]
        quoted = ",".join("'" + value.replace("'", "''") + "'" for value in arguments)
        harness.write_text(
            ("$PSNativeCommandArgumentPassing='Standard'\n" if scenario == "zero-report" or object_pipeline
             else "$PSNativeCommandArgumentPassing='Legacy'\n")
            + f"$forward=@({quoted})\n"
            + ("@('object-pipeline-canary-1','object-pipeline-canary-2') | " if object_pipeline else "")
            + f"& '{str(entry).replace(chr(39), chr(39)*2)}' @forward\n"
            "exit $LASTEXITCODE\n", encoding="utf-8-sig",
        )
        command = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)]
    original_slot, original_payload = snapshot(slot), snapshot(payload)
    samples: list[float] = []
    expected_lookup = f"python find --no-project --managed-python --no-python-downloads {python}"
    expected_calls = [] if missing else [expected_lookup]
    if not missing and host != "bash":
        expected_calls = [
            "--version",
            "python find --no-project --system --managed-python --no-python-downloads cpython@3.11.18",
            expected_lookup,
        ]
    for cycle in range(1 if missing else 2):
        started = time.monotonic()
        result = subprocess.run(
            command, env=env, cwd=tmp_path, input=native_input,
            capture_output=True, text=True, encoding="utf-8", timeout=35, creationflags=HEADLESS,
        )
        samples.append(time.monotonic() - started)
        assert not Path(env["AMBIENT_MARKER"]).exists()
        assert "installer should not run" not in result.stderr, result.stdout + result.stderr
        assert snapshot(slot) == original_slot and snapshot(payload) == original_payload
        expected_code = 126 if missing else -15 if scenario == "signal" else int(env["APPLICATION_RESULT"])
        assert result.returncode == expected_code, result.stdout + result.stderr
        lookups = uv_log.read_text(encoding="utf-8").splitlines() if uv_log.exists() else []
        assert lookups == expected_calls * (cycle + 1), result.stdout + result.stderr
        assert calls.read_text(encoding="utf-8").splitlines() == (
            ["status", *(["validate"] if context else [])] * (cycle + 1)
        )
        if missing:
            assert "application runtime admission" in result.stderr or "uv is unavailable" in result.stderr
            assert not result.stdout and not proof.exists(), result.stdout + result.stderr
            continue
        assert result.stdout.strip() == "application stdout" and "application stderr" in result.stderr
        if "APPLICATION_PID_PROOF" in env:
            assert Path(env["APPLICATION_PID_PROOF"]).read_text() == Path(env["GATE_PID_PROOF"]).read_text()
        assert json.loads(proof.read_text(encoding="utf-8")) == {
            "python": str(python), "prefix": str(slot), "version": [3, 10, 20],
            "argv": arguments, "stdin": expected_input, "cwd": str(tmp_path),
            "root": str(root), "state": str(root), "context": str(context) if context else None,
            "selector": "unrelated-python", "isolated": int(scenario in {"readiness", "contract"}),
            "bytecode": True,
        }
        reader = packaged_command / "scripts/command-errors.pyz"
        for kind in ("recent", "traces"):
            fresh = subprocess.run(
                [str(python), "-I", "-B", str(reader), kind], env=env, cwd=tmp_path,
                capture_output=True, text=True, timeout=15, creationflags=HEADLESS,
            )
            assert fresh.returncode == 0, fresh.stderr
            records = json.loads(fresh.stdout)["records"]
            wrapped = scenario not in {"readiness", "contract", "old-evidence", "unsafe-evidence", "signal"}
            retained = wrapped and (
                os.name == "nt" or kind == "recent" and env["APPLICATION_RESULT"] != "0"
            )
            if retained:
                assert records, {"discovery": json.loads(fresh.stdout), "stderr": result.stderr}
                assert all(row["command"] == "agent-containers" for row in records)
                # Shutdown delivery is bounded; dropped evidence must be reported, never silent.
                incomplete = "Automatic command evidence incomplete" in result.stderr
                observed = {"records": records, "stderr": result.stderr}
                if kind == "traces":
                    codes = {row["code"] for row in records}
                    expected = {"application-start", "application-system-exit"}
                    if incomplete:
                        assert "application-start" in codes and codes <= expected, observed
                    else:
                        assert codes == expected, observed
                elif scenario == "zero-report" and os.name == "nt" and not incomplete:
                    assert any(row["code"] == "error-log-record" for row in records), observed
            else:
                assert not records
            assert not any(value in json.dumps(records) for value in (
                "foreground input", "object-pipeline-canary", "quote", "space value", "private-", str(tmp_path),
            ))
        if host == "bash" and scenario == "current":
            assert descriptors.read_text(encoding="utf-8").splitlines() == (
                [f"application-fd-{fd}" for fd in range(5, 10)]
                + [f"caller-fd-{fd}" for fd in range(5, 10)]
            ) * (cycle + 1)
    record_property("containers_command_admission", json.dumps({
        "shell": host, "scenario": scenario, "materialized": materialized,
        "samples_seconds": samples, "network": "disabled", "runtime_python": "3.10.20",
        "bootstrap_python": "3.11.18", "uv_calls": len(lookups),
    }))
    if host == "bash" and scenario == "namespaced" and os.name != "nt":
        # A namespace poller may request the admitted launch once and replay it.
        proof.unlink()
        planned = subprocess.run(
            command, env={**env, "COPILOT_EXTENSIONS_LAUNCH_PLAN": "v1"}, cwd=tmp_path,
            capture_output=True, text=True, encoding="utf-8", timeout=35, creationflags=HEADLESS,
        )
        assert planned.returncode == 0 and not proof.exists(), planned.stdout + planned.stderr
        plan = json.loads(planned.stdout)
        assert plan["contract"] == "copilot-extensions.launch-plan/v1"
        assert (plan["runtimeRoot"], plan["cwd"], plan["argv"][0]) == (str(root), str(tmp_path), str(python))
        assert [check[0] for check in plan["checks"]] == ["status", "validate"]
        assert "COPILOT_EXTENSIONS_LAUNCH_PLAN" not in plan["environment"]
        admitted = uv_log.read_text(encoding="utf-8"), calls.read_text(encoding="utf-8")
        replayed = subprocess.run(
            plan["argv"], env=plan["environment"], cwd=plan["cwd"], input=native_input,
            capture_output=True, text=True, encoding="utf-8", timeout=35, creationflags=HEADLESS,
        )
        assert replayed.returncode == int(env["APPLICATION_RESULT"]), replayed.stdout + replayed.stderr
        assert replayed.stdout.strip() == "application stdout"
        assert (uv_log.read_text(encoding="utf-8"), calls.read_text(encoding="utf-8")) == admitted
        assert json.loads(proof.read_text(encoding="utf-8"))["context"] == str(context)
