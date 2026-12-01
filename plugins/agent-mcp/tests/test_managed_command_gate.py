"""Real prepared-only UV admission before MCP foreground application entry."""
from __future__ import annotations

from collections.abc import Callable
import hashlib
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

from .managed_hook_fixture import HEADLESS, PLUGIN, REPO
from .managed_hook_fixture import packaged_hooks as packaged_hooks
from .managed_hook_fixture import prepared_helper as prepared_helper
from .test_payload_invocation import _fake_runtime_gate_payload

SCENARIOS = (
    "current", "lkg", "newest", "namespaced", "readiness",
    "missing-uv", "missing-provider", "missing-capture",
)


def _snapshot(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*") if path.is_file()
    }


@pytest.fixture(scope="module")
def application_python(prepared_helper: tuple[Path, Path, Path]) -> Path:
    uv, _, store = prepared_helper
    result = subprocess.run(
        [str(uv), "python", "find", "--no-project", "--system", "--managed-python",
         "--no-python-downloads", "cpython@3.10.20"],
        env={**os.environ, "UV_PYTHON_INSTALL_DIR": str(store)},
        capture_output=True, text=True, timeout=15, creationflags=HEADLESS,
    )
    if result.returncode:
        pytest.skip("This acquisition-free control requires prepared CPython 3.10.20")
    return Path(result.stdout.strip()).resolve()


@pytest.mark.parametrize("host", ["bash", "pwsh", "powershell"])
@pytest.mark.parametrize("materialized", [False, True], ids=["raw", "materialized"])
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_ready_command_admits_exact_prepared_application(
    tmp_path: Path, host: str, materialized: bool, scenario: str,
    prepared_helper: tuple[Path, Path, Path], application_python: Path,
    packaged_hooks: Path, record_property: Callable[[str, object], None],
    evidence_case: str = "normal",
) -> None:
    if (host == "bash") == (os.name == "nt"):
        pytest.skip("This control requires the addressed native shell")
    shell = shutil.which(host)
    if not shell:
        pytest.skip(f"{host} unavailable")
    uv, bootstrap, store = prepared_helper
    assert bootstrap != application_python
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    legacy = home / ".agent-mcp"
    root = tmp_path / "selected application's \u03bb root" if scenario == "namespaced" else legacy
    payload = _fake_runtime_gate_payload(
        tmp_path / "source/plugins/agent-mcp",
        windows=host != "bash", runtime_root=root,
    )
    scripts = payload / "scripts"
    evidence_owner = runpy.run_path(str(REPO / "libs/payload-invocation/command_evidence.py"))
    build_archive = cast(Callable[[Path], bytes], evidence_owner["archive"])
    build_native = cast(Callable[[Path], dict[str, bytes]], evidence_owner["native_files"])
    archive = scripts / "command-errors.pyz"
    archive.write_bytes(build_archive(REPO))
    for name, content in build_native(REPO).items():
        target = scripts / "command-errors" / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(content)
    if evidence_case == "missing-archive":
        archive.rename(archive.with_suffix(".unavailable"))
    elif evidence_case == "missing-native":
        support = scripts / "command-errors" / (
            "command-errors.sh" if host == "bash" else "command-errors.ps1"
        )
        support.rename(support.with_suffix(".unavailable"))
    suffix = "sh" if host == "bash" else "ps1"
    shutil.copy2(PLUGIN / "scripts" / f"resolve-runtime.{suffix}", scripts)
    shutil.copytree(packaged_hooks / "scripts/_bootstrap_python", scripts / "_bootstrap_python",
                    dirs_exist_ok=True)
    shutil.copytree(PLUGIN / "bin", payload / "bin")
    for name in ("versioned_runtime_probe.py", "readiness-isolation.json"):
        source = PLUGIN / ("scripts" if name.endswith(".py") else "") / name
        shutil.copy2(source, scripts / name if name.endswith(".py") else payload / name)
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
        # Source layout uses the canonical capture, not a local fake or fallback copy.
        capture = payload.parents[1] / "libs/agent-procutil/src/agent_procutil/native_capture.sh"
        capture.parent.mkdir(parents=True)
        shutil.copy2(REPO / "libs/agent-procutil/src/agent_procutil/native_capture.sh", capture)
        (scripts / "native_capture.sh").unlink(missing_ok=True)
    provider = scripts / "_bootstrap_python" / f"bootstrap-uv.{suffix}"
    invocation = '    exec "$@"\n' if host == "bash" else "    $result = & $InvokeCaptured @options\n"
    observation = (
        '    printf "%s\\n" "${*:2}" >> "$MCP_UV_LOG"\n' if host == "bash" else
        '    [IO.File]::AppendAllText($env:MCP_UV_LOG, ($Arguments -join " ") + "`n")\n'
    )
    original = provider.read_text(encoding="utf-8")
    assert original.count(invocation) == 1
    provider.write_text(original.replace(invocation, observation + invocation), encoding="utf-8")
    tools = tmp_path / "private tools"
    tools.mkdir()
    if os.name != "nt":
        for name in ("bash", "dirname", "awk", "tr", "sed", "date", "sort", "find",
                     "mktemp", "mkfifo", "sleep", "rm", "rmdir", "mkdir", "cat",
                     "grep", "cut", "flock", "ln", "readlink", "stat", "tail", "mv"):
            executable = shutil.which(name)
            if name == "flock" and sys.platform == "darwin":
                continue
            assert executable, name
            (tools / name).symlink_to(executable)
    for name in ("python", "python3", "py"):
        poison = tools / (name + ".cmd" if os.name == "nt" else name)
        poison.write_text(
            '@echo off\n> "%AMBIENT_MARKER%" echo called\nexit /b 91\n' if os.name == "nt" else
            '#!/bin/sh\nprintf called > "$AMBIENT_MARKER"\nexit 91\n',
            encoding="utf-8",
        )
        poison.chmod(0o700)
    if scenario != "missing-uv":
        shutil.copy2(uv, tools / uv.name)
    env = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home), "PATH": str(tools),
        "UV_PYTHON_INSTALL_DIR": str(store), "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
        "UV_OFFLINE": "1", "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never",
    }
    for name in ("BASH_ENV", "ENV", "COPILOT_EXTENSIONS_CONTEXT"):
        env.pop(name, None)
    slot = root / "versions/1.2.3"
    built = subprocess.run(
        [str(uv), "venv", "--no-project", "--no-python-downloads",
         "--python", str(application_python), str(slot)],
        env=env, capture_output=True, text=True, timeout=20, creationflags=HEADLESS,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = slot / ("Lib/site-packages" if os.name == "nt" else "lib/python3.10/site-packages")
    package = site / "agent_mcp"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import json,os,sys\nfrom pathlib import Path\n"
        "if os.environ.get('INHERITED_FD_TARGET'):\n"
        " for fd in range(5,10): os.write(fd,('application-fd-%s\\n'%fd).encode())\n"
        "value={'python':sys.executable,'prefix':sys.prefix,'version':list(sys.version_info[:3]),"
        "'argv':sys.argv[1:],'stdin':sys.stdin.read(),'cwd':os.getcwd(),"
        "'root':os.environ.get('AGENT_MCP_HOME'),'context':os.environ.get('COPILOT_EXTENSIONS_CONTEXT'),"
        "'selector':os.environ.get('UV_PYTHON'),'isolated':sys.flags.isolated,"
        "'bytecode':sys.dont_write_bytecode}\n"
        "if os.environ.get('EVIDENCE_CASE')=='unsupported-emitter':\n"
        " value['automatic_owner_absent']=getattr("
        "sys.modules['_command_evidence.process_telemetry.command_entry'],'_REPORT_OWNER') is None\n"
        "Path(os.environ['APPLICATION_PROOF']).write_text(json.dumps(value),encoding='utf-8')\n"
        "print('application stdout')\nprint('application stderr',file=sys.stderr)\n"
        "mode=os.environ.get('EVIDENCE_CASE')\n"
        "if mode=='exception': raise RuntimeError('private-evidence-canary')\n"
        "if mode=='report':\n import logging\n logging.error('private-evidence-canary')\n"
        "raise SystemExit(0 if mode in ('success','report') else 37)\n",
        encoding="utf-8",
    )
    descriptor = slot / "share/copilot-extensions/agent_mcp/readiness-isolation.json"
    descriptor.parent.mkdir(parents=True)
    shutil.copy2(PLUGIN / "readiness-isolation.json", descriptor)
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": "1.2.3", "completed_at": "fixture", "pid": 0,
    }), encoding="utf-8")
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
        "runtimeRoot": str(root), "context": str(context) if context else "",
        "installGeneration": 7,
    }
    uv_log, proof = tmp_path / "uv-calls", tmp_path / "application.json"
    env.update(
        AGENT_MCP_HOME=str(legacy), AGENT_MCP_PAYLOAD_ROOT=str(payload),
        TEST_STATUS_JSON=json.dumps(decision), TEST_VALIDATE_JSON=json.dumps({"generation": 7}),
        APPLICATION_PROOF=str(proof), MCP_UV_LOG=str(uv_log), AMBIENT_MARKER=str(tmp_path / "ambient-ran"),
        UV_PYTHON="unrelated-python", UV_NO_MANAGED_PYTHON="1",
        UV_CONFIG_FILE="missing-relative.toml", UV_NO_CONFIG="false",
        VIRTUAL_ENV="unrelated", CONDA_PREFIX="unrelated", PYTHONPATH="unrelated", PYTHONHOME="unrelated",
        PYTHONDONTWRITEBYTECODE="1",
        EVIDENCE_CASE=evidence_case,
    )
    if context:
        env["COPILOT_EXTENSIONS_CONTEXT"] = str(context)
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
    arguments = ["installer-readiness"] if scenario == "readiness" else [
        "call", "space value", 'quote"value', "", "end\\", "\u03bb",
    ]
    command = [shell, str(payload / "bin/agent-mcp"), *arguments]
    descriptors = tmp_path / "inherited-fds"
    if host == "bash" and scenario == "current":
        env["INHERITED_FD_TARGET"] = str(descriptors)
        command = [
            shell, "-c",
            'exec 5>>"$INHERITED_FD_TARGET" 6>>"$INHERITED_FD_TARGET" '
            '7>>"$INHERITED_FD_TARGET" 8>>"$INHERITED_FD_TARGET" 9>>"$INHERITED_FD_TARGET"\n'
            '"$@"\ncode=$?\n'
            "printf 'caller-fd-5\\n' >&5\nprintf 'caller-fd-6\\n' >&6\n"
            "printf 'caller-fd-7\\n' >&7\nprintf 'caller-fd-8\\n' >&8\n"
            'printf "caller-fd-9\\n" >&9\nexit "$code"\n',
            "mcp-inherited-descriptors", *command,
        ]
    elif host != "bash":
        harness = tmp_path / "invoke.ps1"
        quoted = ",".join("'" + value.replace("'", "''") + "'" for value in arguments)
        harness.write_text(
            ("$PSNativeCommandArgumentPassing='Standard'\n" if evidence_case == "shadow-standard" else
             "$PSNativeCommandArgumentPassing='Legacy'\n")
            +
            f"$forward=@({quoted})\n& '{str(payload / 'bin/agent-mcp.ps1').replace(chr(39), chr(39)*2)}' @forward\n"
            "exit $LASTEXITCODE\n", encoding="utf-8-sig",
        )
        command = [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)]
    original_slot, original_payload = _snapshot(slot), _snapshot(payload)
    samples = []
    refused = scenario.startswith("missing-")
    expected_code = 126 if refused else (
        0 if evidence_case in {"success", "report"} else 1 if evidence_case == "exception" else 37
    )
    expected_lookup = f"python find --no-project --managed-python --no-python-downloads {python}"
    for cycle in range(1 if refused else 2):
        started = time.monotonic()
        result = subprocess.run(
            command, env=env, cwd=tmp_path, input="foreground input\n",
            capture_output=True, text=True, encoding="utf-8", timeout=35, creationflags=HEADLESS,
        )
        samples.append(time.monotonic() - started)
        assert not Path(env["AMBIENT_MARKER"]).exists()
        assert "installer should not run" not in result.stderr, result.stdout + result.stderr
        assert _snapshot(slot) == original_slot and _snapshot(payload) == original_payload
        assert result.returncode == expected_code, result.stdout + result.stderr
        calls = uv_log.read_text(encoding="utf-8").splitlines() if uv_log.exists() else []
        assert calls == ([] if refused else [expected_lookup] * (cycle + 1)), result.stdout + result.stderr
        if scenario != "readiness" and evidence_case != "missing-archive":
            reader_env = {key: value for key, value in env.items() if key not in {"PYTHONPATH", "PYTHONHOME"}}
            readback = subprocess.run(
                [str(bootstrap), "-I", "-B", str(archive), "recent"],
                env=reader_env, capture_output=True, text=True, timeout=15, creationflags=HEADLESS,
            )
            assert readback.returncode == 0, readback.stderr
            assert "private-evidence-canary" not in readback.stdout
            assert "foreground input" not in readback.stdout and 'quote\\"value' not in readback.stdout
            records = cast(list[dict[str, object]], json.loads(readback.stdout)["records"])
            diagnostic = result.stdout + result.stderr + readback.stdout + readback.stderr
            native_supported = (
                host == "bash" and sys.platform == "linux"
                or host != "bash" and os.name == "nt"
            )
            if evidence_case == "unsupported-emitter":
                assert json.loads(readback.stdout)["automatic_reports"]["supported"] is False
            if evidence_case == "missing-native" or refused and not native_supported:
                assert not records and "evidence unavailable" in result.stderr, diagnostic
            elif evidence_case == "success":
                assert not records, diagnostic
            else:
                code = "python-unavailable" if refused else (
                    "error-log-record" if evidence_case == "report" else
                    "uncaught-exception" if evidence_case == "exception" else "nonzero-exit"
                )
                assert any(
                    row["code"] == code and row["command"] == "agent-mcp" for row in records
                ), diagnostic
            if os.name == "nt" and not refused:
                traceback = subprocess.run(
                    [str(bootstrap), "-I", "-B", str(archive), "traces", "--command", "agent-mcp"],
                    env=reader_env, capture_output=True, text=True, timeout=15, creationflags=HEADLESS,
                )
                assert traceback.returncode == 0, traceback.stderr
                assert "private-evidence-canary" not in traceback.stdout
                traces = cast(list[dict[str, object]], json.loads(traceback.stdout)["records"])
                trace_diagnostic = diagnostic + traceback.stdout + traceback.stderr
                assert any(row["code"] == "application-start" for row in traces), trace_diagnostic
                assert any(row["code"] in {
                    "application-returned", "application-system-exit", "application-exception",
                } for row in traces), trace_diagnostic
        if refused:
            assert result.returncode == 126 and not result.stdout, result.stdout + result.stderr
            assert not proof.exists()
            continue
        if evidence_case == "missing-archive":
            assert "command evidence support unavailable; original command continues" in result.stderr
        assert result.returncode == expected_code, result.stdout + result.stderr
        assert result.stdout.strip() == "application stdout" and "application stderr" in result.stderr
        actual = json.loads(proof.read_text(encoding="utf-8"))
        assert actual == {
            "python": str(python), "prefix": str(slot), "version": [3, 10, 20],
            "argv": arguments, "stdin": "foreground input\n", "cwd": str(tmp_path),
            "root": str(root), "context": str(context) if context else None,
            "selector": "unrelated-python", "isolated": int(scenario == "readiness"),
            "bytecode": True,
            **({"automatic_owner_absent": True} if evidence_case == "unsupported-emitter" else {}),
        }
        if host == "bash" and scenario == "current":
            assert descriptors.read_text(encoding="utf-8").splitlines() == (
                [f"application-fd-{fd}" for fd in range(5, 10)]
                + [f"caller-fd-{fd}" for fd in range(5, 10)]
            ) * (cycle + 1)
    record_property("mcp_command_admission", json.dumps({
        "shell": host, "scenario": scenario, "materialized": materialized,
        "samples_seconds": samples, "network": "disabled", "runtime_python": "3.10.20",
        "bootstrap_python": "3.11.18", "application_uv_lookups": len(calls),
    }))


@pytest.mark.parametrize("evidence_case", [
    "success", "report", "exception", "missing-archive", "missing-native", "shadow-standard",
])
def test_windows_command_evidence_controls(
    tmp_path: Path, evidence_case: str, prepared_helper: tuple[Path, Path, Path],
    application_python: Path, packaged_hooks: Path,
    record_property: Callable[[str, object], None],
) -> None:
    if os.name != "nt":
        pytest.skip("Automatic entry/report scopes are Windows-qualified only")
    test_ready_command_admits_exact_prepared_application(
        tmp_path, "powershell", False,
        "missing-uv" if evidence_case == "missing-native" else "current",
        prepared_helper, application_python, packaged_hooks, record_property, evidence_case,
    )


@pytest.mark.parametrize("plugin", ["agent-mcp", "agent-vault", "agent-index"])
def test_native_early_refusal_has_fresh_reader_evidence(
    tmp_path: Path, plugin: str, host: str | None = None,
) -> None:
    host = host or ("powershell" if os.name == "nt" else "bash")
    shell = shutil.which(host)
    if not shell:
        pytest.skip(f"{host} unavailable")
    payload = tmp_path / plugin
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    suffix = "sh" if host == "bash" else "ps1"
    gate = scripts / f"runtime-gate.{suffix}"
    shutil.copy2(REPO / "plugins" / plugin / "scripts" / gate.name, gate)
    (payload / "pyproject.toml").write_text('version = "1.2.3"\n', encoding="utf-8")
    owner = runpy.run_path(str(REPO / "libs/payload-invocation/command_evidence.py"))
    archive = scripts / "command-errors.pyz"
    archive.write_bytes(cast(Callable[[Path], bytes], owner["archive"])(REPO))
    for name, content in cast(Callable[[Path], dict[str, bytes]], owner["native_files"])(REPO).items():
        target = scripts / "command-errors" / name
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(content)
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("AGENT_MCP_", "AGENT_VAULT_", "AGENT_INDEX_", "COPILOT_EXTENSIONS_"))
        and key not in {"PYTHONHOME", "PYTHONPATH"}
    }
    env.update(HOME=str(home), USERPROFILE=str(home), AGENT_INDEX_REPO=str(tmp_path))
    command = [shell, str(gate), "private-evidence-canary"] if host == "bash" else [
        shell, "-NoProfile", "-NonInteractive", "-File", str(gate), "private-evidence-canary",
    ]
    result = subprocess.run(
        command,
        env=env, cwd=tmp_path, input="private-evidence-canary\n",
        capture_output=True, text=True, timeout=15, creationflags=HEADLESS,
    )
    assert result.returncode == (1 if plugin == "agent-index" else 126), result.stderr
    assert not result.stdout
    readback = subprocess.run(
        [sys.executable, "-I", "-B", str(archive), "recent"],
        env=env, capture_output=True, text=True, timeout=15, creationflags=HEADLESS,
    )
    assert readback.returncode == 0, readback.stderr
    assert "private-evidence-canary" not in readback.stdout
    records = cast(list[dict[str, object]], json.loads(readback.stdout)["records"])
    native_supported = (
        host == "bash" and sys.platform == "linux"
        or host != "bash" and os.name == "nt"
    )
    if not native_supported:
        assert not records, readback.stdout
        assert "command evidence unavailable" in result.stderr, result.stderr
        return
    assert len(records) == 1
    assert records[0]["command"] == plugin
    assert records[0]["source"] == plugin + "-runtime-gate"
    assert records[0]["code"] == (
        "explicit-error" if host == "bash" and plugin == "agent-index" else "entrypoint-unavailable"
    )
    assert records[0]["exit_code"] == result.returncode


@pytest.mark.parametrize("plugin", ["agent-mcp", "agent-vault", "agent-index"])
def test_posix_powershell_native_evidence_is_unavailable(tmp_path: Path, plugin: str) -> None:
    if os.name == "nt":
        pytest.skip("This control addresses the unsupported POSIX PowerShell emitter")
    test_native_early_refusal_has_fresh_reader_evidence(tmp_path, plugin, host="pwsh")


@pytest.mark.parametrize("evidence_case", ["missing-archive", "missing-native", "unsupported-emitter"])
@pytest.mark.parametrize("materialized", [False, True], ids=["raw", "materialized"])
def test_posix_optional_evidence_controls(
    tmp_path: Path, evidence_case: str, materialized: bool,
    prepared_helper: tuple[Path, Path, Path], application_python: Path, packaged_hooks: Path,
    record_property: Callable[[str, object], None],
) -> None:
    if sys.platform != "linux":
        pytest.skip("This control addresses the Linux native emitter")
    test_ready_command_admits_exact_prepared_application(
        tmp_path, "bash", materialized,
        "missing-uv" if evidence_case == "missing-native" else "current",
        prepared_helper, application_python, packaged_hooks, record_property, evidence_case,
    )
