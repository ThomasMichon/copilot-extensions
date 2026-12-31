"""Real prepared UV and inert engine commands; no engine service or model starts."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys
import time
from types import ModuleType
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_procutil import windowless_python_env
from agent_procutil import managed_python
from agent_procutil.daemon_instances import daemon_test_lifecycle
from agent_procutil.managed_python import _SELECTION_ENV
from agent_procutil.owned_process import run_caller_owned

from test_install_engine_adoption import function, stage_index_installer

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def engine_daemon() -> Any:
    directory = ROOT / "plugins/agent-index/src/agent_index/engine"
    package = ModuleType("_managed_index_engine_source")
    package.__path__ = [str(directory)]
    sys.modules[package.__name__] = package
    spec = importlib.util.spec_from_file_location(
        package.__name__ + ".daemon", directory / "daemon.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def prepared_engine(tmp_path: Path, engine_daemon: Any) -> tuple[Path, Path, Path, Path]:
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("Prepare UV before running this acquisition-free control")
    env = {k: v for k, v in os.environ.items() if k.upper() not in _SELECTION_ENV}
    env.update(UV_NO_CONFIG="1", UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never")
    if "UV_PYTHON_INSTALL_DIR" not in env and os.name != "nt":
        # The contained runner changes HOME after preparing its managed Python.
        env["UV_PYTHON_INSTALL_DIR"] = str(
            Path(getattr(sys, "_base_executable", sys.executable)).resolve().parents[2]
        )

    def run(command: Any) -> Any:
        return run_caller_owned(
            command, timeout=20, input_text="", env=env,
            max_stdout_bytes=65536, max_stderr_bytes=65536,
        )

    found = run([uv, "python", "find", "--no-project", "--system",
                 "--managed-python", "--no-python-downloads", "cpython@3.10.20"])
    if found.returncode and "No interpreter found" in found.stderr:
        pytest.skip("Prepare managed CPython 3.10.20 before this offline control")
    assert found.returncode == 0, found.stderr
    home = tmp_path / "engine \u03bb's"
    home.mkdir()
    slot = home / "versions" / "1.0.0"
    built = run([uv, "venv", "--no-project", "--no-python-downloads", "--python",
                 found.stdout.strip(), str(slot)])
    assert built.returncode == 0, built.stderr
    for source in (ROOT / "libs/versioned-runtime").glob("versioned_runtime*.py"):
        shutil.copyfile(source, home / source.name)
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": slot.name, "completed_at": "fixture", "pid": 0, "payload_hash": "a" * 64,
    }), encoding="utf-8")
    (home / "current-version").write_text(slot.name, encoding="utf-8")
    python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = slot / ("Lib/site-packages" if os.name == "nt" else "lib/python3.10/site-packages")
    app = site / "agent_index_engine"
    app.mkdir()
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "app.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'args':sys.argv[1:],'prefix':sys.prefix,"
        "'version':list(sys.version_info[:2]),'isolated':sys.flags.isolated,"
        "'bytecode':sys.dont_write_bytecode,'cwd':os.getcwd()}))\n"
        "raise SystemExit(17)\n", encoding="utf-8",
    )
    (site / "uvicorn.py").write_text("def run(*a, **k): pass\n", encoding="utf-8")
    tools = tmp_path / "UV only"
    tools.mkdir()
    shutil.copy2(uv, tools / Path(uv).name)
    for name in ("python", "python3", "py"):
        poison = tools / (name + ".cmd" if os.name == "nt" else name)
        poison.write_text(
            "@exit /b 99\r\n" if os.name == "nt" else "#!/bin/sh\nexit 99\n",
            encoding="utf-8",
        )
        poison.chmod(0o700)
    return home, slot, python, tools


@pytest.mark.parametrize("scenario", ["current", "last-good", "legacy", "missing-uv"])
def test_real_prepared_engine_child(
    prepared_engine: tuple[Path, Path, Path, Path], engine_daemon: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scenario: str, record_property: Any,
) -> None:
    home, slot, python, tools = prepared_engine
    if scenario == "last-good":
        (home / "current-version").write_text("incomplete", encoding="utf-8")
        (home / "last-known-good").write_text(slot.name, encoding="utf-8")
    elif scenario == "legacy":
        (home / "current-version").unlink()
        legacy = home / ".venv"
        slot.rename(legacy)
        slot = legacy
        python = slot / python.relative_to(home / "versions/1.0.0")
    before = {str(p.relative_to(slot)): p.read_bytes() for p in slot.rglob("*") if p.is_file()}
    monkeypatch.chdir(tmp_path)
    for key in _SELECTION_ENV:
        monkeypatch.setenv(key, "foreign-selection")
    monkeypatch.setenv("PATH", str(tools) if scenario != "missing-uv" else str(tmp_path / "absent"))
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(tmp_path / "nondefault managed store"))
    monkeypatch.setenv("UV_NO_CONFIG", "false")
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("AGENT_INDEX_ENGINE_HOST", "127.0.0.1")
    monkeypatch.setenv("AGENT_INDEX_ENGINE_PORT", "8421")
    inherited = dict(os.environ)
    samples = []
    lookups: list[list[str]] = []
    capture = run_caller_owned

    def counted_lookup(command: list[str], **kwargs: Any) -> Any:
        lookups.append(command)
        return capture(command, **kwargs)

    monkeypatch.setattr(managed_python, "run_caller_owned", counted_lookup)
    for cycle in range(2):
        started = time.monotonic()
        if scenario == "missing-uv":
            with pytest.raises(FileNotFoundError, match="UV is unavailable"):
                engine_daemon.engine_command(home)
            samples.append(time.monotonic() - started)
            continue
        command = engine_daemon.engine_command(home)
        command = engine_daemon._with_log_level_bootstrap(command)
        command += ["literal spaces", "", "\u03bb's"]
        result = run_caller_owned(
            command, timeout=10, input_text="",
            env={**os.environ, **windowless_python_env(str(python))},
            max_stdout_bytes=65536, max_stderr_bytes=65536,
        )
        assert result.returncode == 17, result.stderr
        assert not result.stderr
        payload = json.loads(result.stdout)
        assert Path(payload["prefix"]) == slot
        assert payload["version"] == [3, 10]
        assert payload["isolated"] == 1 and payload["bytecode"] is True
        assert Path(payload["cwd"]) == tmp_path
        assert payload["args"] == [
            "--host", "127.0.0.1", "--port", "8421", "literal spaces", "", "\u03bb's",
        ]
        samples.append(time.monotonic() - started)
    assert dict(os.environ) == inherited
    assert len(lookups) == (0 if scenario == "missing-uv" else 2)
    assert before == {str(p.relative_to(slot)): p.read_bytes() for p in slot.rglob("*") if p.is_file()}
    record_property("index_managed_engine_launch", json.dumps({
        "scenario": scenario, "cycles": 2, "samples_seconds": samples,
        "network": "disabled", "runtime_python": "3.10.20",
        "uv_lookups": len(lookups),
        "service_started": False, "cpu_and_tails": "unmeasured",
    }))


@pytest.mark.parametrize("scenario", ["managed", "legacy", "missing-bound-uv"])
def test_real_prepared_indexing_worker(
    prepared_engine: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path, scenario: str, record_property: Any,
) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "plugins/agent-index/src"))
    from agent_index.indexing import runner

    _, slot, python, tools = prepared_engine
    site = slot / ("Lib/site-packages" if os.name == "nt" else "lib/python3.10/site-packages")
    app = site / "agent_index"
    app.mkdir()
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "__main__.py").write_text(
        "import json, os, sys\n"
        "print(json.dumps({'args':sys.argv[1:],'prefix':sys.prefix,"
        "'version':list(sys.version_info[:2]),'isolated':sys.flags.isolated,"
        "'bytecode':sys.dont_write_bytecode,'cwd':os.getcwd(),"
        "'generation':os.environ.get('AGENT_INDEX_RUNTIME_VERSION'),"
        "'lease':os.environ.get('AGENT_INDEX_MANAGED_PYTHON')}))\n",
        encoding="utf-8",
    )
    uv = tools / ("uv.exe" if os.name == "nt" else "uv")
    monkeypatch.setenv(
        "AGENT_INDEX_UV", str(uv if scenario != "missing-bound-uv" else tmp_path / "absent"),
    )
    monkeypatch.setenv("PATH", str(tmp_path / "no ambient tools"))
    monkeypatch.setenv("PYTHONPATH", "foreign-path")
    monkeypatch.setenv("PYTHONHOME", "foreign-home")
    monkeypatch.setenv("UV_PYTHON", "foreign-selection")
    monkeypatch.setenv("VIRTUAL_ENV", "foreign-environment")
    monkeypatch.setenv("AGENT_INDEX_RUNTIME_VERSION", "selected-generation")
    if scenario == "managed":
        monkeypatch.setenv("AGENT_INDEX_MANAGED_PYTHON", str(python))
    else:
        monkeypatch.delenv("AGENT_INDEX_MANAGED_PYTHON", raising=False)
    monkeypatch.setattr(runner, "sys", SimpleNamespace(executable=str(python)))
    instance = cast(
        runner.TaskRunner, SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
    )
    original = {
        str(path.relative_to(slot)): path.read_bytes()
        for path in slot.rglob("*") if path.is_file()
    }
    inherited = dict(os.environ)
    lookups: list[list[str]] = []
    capture = run_caller_owned

    def counted_lookup(command: list[str], **kwargs: Any) -> Any:
        lookups.append(command)
        return capture(command, **kwargs)

    monkeypatch.setattr(managed_python, "run_caller_owned", counted_lookup)
    samples = []
    for cycle in range(2):
        started = time.monotonic()
        if scenario == "missing-bound-uv":
            with pytest.raises(FileNotFoundError, match="Selected UV"):
                runner.TaskRunner._spawn_worker(instance, "inert task")
            assert not (tmp_path / "worker.log").exists()
        else:
            proc = runner.TaskRunner._spawn_worker(instance, "inert task")
            try:
                assert proc.wait(timeout=10) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)
            lines = (tmp_path / "worker.log").read_text(encoding="utf-8").splitlines()
            assert len(lines) == cycle + 1
            payload = json.loads(lines[-1])
            assert payload["args"] == ["index-worker", "--task", "inert task"]
            assert Path(payload["prefix"]) == slot
            assert Path(payload["cwd"]) == slot
            assert payload["version"] == [3, 10]
            assert payload["isolated"] == 1 and payload["bytecode"] is True
            assert payload["generation"] == "selected-generation"
            assert payload["lease"] == (str(python) if scenario == "managed" else None)
        samples.append(time.monotonic() - started)
    assert dict(os.environ) == inherited
    assert len(lookups) == (0 if scenario == "missing-bound-uv" else 2)
    assert original == {
        str(path.relative_to(slot)): path.read_bytes()
        for path in slot.rglob("*") if path.is_file()
    }
    record_property("index_managed_worker_launch", json.dumps({
        "scenario": scenario, "cycles": 2, "samples_seconds": samples,
        "uv_lookups": len(lookups), "network": "disabled", "runtime_python": "3.10.20",
        "bound_uv_on_path": False, "indexing_started": False,
    }))


@pytest.mark.parametrize(
    ("engine_env", "expected_engine_port"),
    [
        (None, "8421"),
        pytest.param(
            "AGENT_INDEX_PORT=19422\n", "19422",
            marks=pytest.mark.skipif(os.name == "nt", reason="Bash runtime contract"),
        ),
        pytest.param(
            "AGENT_INDEX_PORT=not-an-integer\n", "8421",
            marks=pytest.mark.skipif(os.name == "nt", reason="Bash runtime contract"),
        ),
    ],
)
def test_real_service_foreground_keeps_bound_uv_and_selected_environment(
    prepared_engine: tuple[Path, Path, Path, Path], tmp_path: Path,
    record_property: Any, engine_env: str | None, expected_engine_port: str,
) -> None:
    home, slot, python, tools = prepared_engine
    if engine_env is not None:
        (home / "engine.env").write_text(engine_env, encoding="utf-8")
    site = slot / ("Lib/site-packages" if os.name == "nt" else "lib/python3.10/site-packages")
    shutil.copytree(
        ROOT / "libs/agent-procutil/src/agent_procutil", site / "agent_procutil",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    index = site / "agent_index"
    engine = index / "engine"
    engine.mkdir(parents=True)
    for package in (index, engine):
        (package / "__init__.py").write_text("", encoding="utf-8")
    shutil.copyfile(
        ROOT / "plugins/agent-index/src/agent_index/index_config.py",
        index / "index_config.py",
    )
    shutil.copyfile(
        ROOT / "plugins/agent-index/src/agent_index/env_resolvers.py",
        index / "env_resolvers.py",
    )
    for name in ("daemon.py", "generation.py"):
        shutil.copyfile(ROOT / "plugins/agent-index/src/agent_index/engine" / name, engine / name)
    calls = tmp_path / "foreground-uv-calls"
    (index / "__main__.py").write_text(
        "import os, sys\n"
        "from agent_procutil import managed_python\n"
        "from agent_index.engine.daemon import run_foreground\n"
        "assert sys.argv[1:] == ['engine', 'run']\n"
        "_capture = managed_python.run_caller_owned\n"
        "def capture(command, **kwargs):\n"
        "    with open(os.environ['INDEX_TEST_UV_CALLS'], 'a') as trace: trace.write('lookup\\n')\n"
        "    return _capture(command, **kwargs)\n"
        "managed_python.run_caller_owned = capture\n"
        "raise SystemExit(run_foreground())\n", encoding="utf-8",
    )
    support = home / "bin"
    support.mkdir()
    assets = {
        "resolve-runtime.sh": "libs/versioned-runtime",
        "resolve-runtime.ps1": "libs/versioned-runtime",
        "bootstrap-uv.sh": "libs/installer-engine",
        "bootstrap-uv.ps1": "libs/installer-engine",
        "bootstrap-capture.ps1": "libs/installer-engine",
        "bootstrap-capture.exe": "libs/installer-engine",
        "native_owned.sh": "libs/agent-procutil/src/agent_procutil",
        "daemon_instance_runtime.pyz": "libs/agent-procutil/src/agent_procutil",
        "service-runtime.sh": "plugins/agent-index/scripts",
        "service-runtime.ps1": "plugins/agent-index/scripts",
    }
    for name, directory in assets.items():
        shutil.copyfile(ROOT / directory / name, support / name)
    uv = tools / ("uv.exe" if os.name == "nt" else "uv")
    if os.name == "nt":
        host = shutil.which("pwsh") or shutil.which("powershell")
        assert host, "This native control requires an existing PowerShell host"
        def quote(value: Path) -> str:
            return "'" + str(value).replace("'", "''") + "'"
        script = tmp_path / "foreground-service.ps1"
        script.write_text(
            "$ErrorActionPreference='Stop'\n"
            f"$env:AGENT_INDEX_ENGINE_HOME={quote(home)}\n"
            f". {quote(support / 'service-runtime.ps1')} -Root {quote(home)} -Uv {quote(uv)}\n"
            "& $IndexServicePython -I -B -X utf8 -m agent_index engine run\n"
            "exit $LASTEXITCODE\n", encoding="utf-8-sig",
        )
        command = [host, "-NoProfile", "-NonInteractive", "-File", str(script)]
    else:
        bash = shutil.which("bash")
        assert bash
        command = [
            bash, str(support / "service-runtime.sh"), str(home), str(uv), "engine", str(python),
        ]
    environment = {
        **os.environ, "PATH": os.defpath, "INDEX_TEST_UV_CALLS": str(calls),
        "AGENT_INDEX_ENGINE_HOST": "127.0.0.1",
        "AGENT_INDEX_UV": "unrelated-inherited-binding",
        "UV_PYTHON": "unrelated", "UV_CONFIG_FILE": "missing-relative.toml",
        "UV_NO_CONFIG": "false", "UV_OFFLINE": "1",
        "UV_PYTHON_INSTALL_DIR": str(tmp_path / "nondefault managed store"),
        "VIRTUAL_ENV": "unrelated", "PYTHONHOME": "unrelated", "PYTHONPATH": "unrelated",
    }
    environment.pop("AGENT_INDEX_ENGINE_PORT", None)
    environment.pop("AGENT_INDEX_PORT", None)
    if os.name == "nt":
        environment["AGENT_INDEX_ENGINE_PORT"] = expected_engine_port
        environment["AGENT_INDEX_PORT"] = expected_engine_port
    before = {str(p.relative_to(slot)): p.read_bytes() for p in slot.rglob("*") if p.is_file()}
    samples = []
    with daemon_test_lifecycle(
        owner="index-inert-foreground", registry_root=tmp_path / "registry",
    ) as context:
        for _cycle in range(2):
            started = time.monotonic()
            result = run_caller_owned(
                command, timeout=20, input_text="", cwd=tmp_path,
                env={**environment, **context},
                max_stdout_bytes=65536, max_stderr_bytes=65536,
            )
            assert result.returncode == 17, result.stdout + result.stderr
            payload = json.loads(result.stdout)
            assert Path(payload["prefix"]) == slot and payload["version"] == [3, 10]
            assert payload["isolated"] == 1 and payload["bytecode"] is True
            assert payload["args"] == [
                "--host", "127.0.0.1", "--port", expected_engine_port,
            ]
            samples.append(time.monotonic() - started)
    assert calls.read_text().splitlines() == ["lookup", "lookup"]
    assert before == {str(p.relative_to(slot)): p.read_bytes() for p in slot.rglob("*") if p.is_file()}
    record_property("index_foreground_engine_launch", json.dumps({
        "cycles": 2, "child_uv_lookups": 2, "samples_seconds": samples,
        "bound_uv_on_path": False, "network": "disabled", "service_started": False,
    }))


@pytest.mark.skipif(os.name != "nt", reason="Native Windows installer management")
@pytest.mark.parametrize("provider", ["wheel", "private"])
@pytest.mark.parametrize("action", ["ensure", "restart", "warm"])
def test_native_engine_management_retains_admitted_uv(
    prepared_engine: tuple[Path, Path, Path, Path], tmp_path: Path,
    provider: str, action: str, record_property: Any,
) -> None:
    home, slot, python, tools = prepared_engine
    uv = tools / "uv.exe"
    payload = stage_index_installer(tmp_path / "source/plugins/agent-index", materialized=True)
    scripts = payload / "scripts"
    primary = tmp_path / "primary"
    primary_slot = primary / "versions/1.0.0"
    built = run_caller_owned(
        [str(uv), "venv", "--no-project", "--no-python-downloads",
         "--python", str(python), str(primary_slot)],
        timeout=20, input_text="", env={
            **os.environ, "UV_NO_CONFIG": "1", "UV_OFFLINE": "1",
        }, max_stdout_bytes=65536, max_stderr_bytes=65536,
    )
    assert built.returncode == 0, built.stderr
    (primary_slot / ".install-complete.json").write_text(json.dumps({
        "version": "1.0.0", "completed_at": "fixture", "pid": 0,
    }), encoding="utf-8")
    (primary / "current-version").write_text("1.0.0", encoding="utf-8")
    site = primary_slot / "Lib/site-packages"
    shutil.copytree(
        ROOT / "libs/agent-procutil/src/agent_procutil", site / "agent_procutil",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    index = site / "agent_index"
    engine = index / "engine"
    engine.mkdir(parents=True)
    for package in (index, engine):
        (package / "__init__.py").write_text("", encoding="utf-8")
    shutil.copyfile(
        ROOT / "plugins/agent-index/src/agent_index/index_config.py",
        index / "index_config.py",
    )
    shutil.copyfile(
        ROOT / "plugins/agent-index/src/agent_index/env_resolvers.py",
        index / "env_resolvers.py",
    )
    for name in ("daemon.py", "generation.py"):
        shutil.copyfile(ROOT / "plugins/agent-index/src/agent_index/engine" / name, engine / name)
    calls = tmp_path / "management-calls"
    (index / "__main__.py").write_text(
        "import json,os,sys\n"
        "from agent_procutil import windowless_python\n"
        "from agent_index.engine.daemon import engine_command\n"
        "if sys.argv[1:3] != ['engine','stop']:\n"
        "    command=engine_command()\n"
        "    assert command[0] == windowless_python(os.environ['INDEX_TEST_ENGINE_PYTHON'])\n"
        "with open(os.environ['INDEX_TEST_CALLS'],'a') as trace:\n"
        "    trace.write(json.dumps({'args':sys.argv[1:],'uv':os.environ.get('AGENT_INDEX_UV'),"
        "'primary':sys.prefix})+'\\n')\n", encoding="utf-8",
    )
    if provider == "private":
        private = primary / "tool/uv.exe"
        private.parent.mkdir()
        shutil.copy2(uv, private)
        uv = private
    env_file = tmp_path / "engine.env"
    env_file.write_text("AGENT_INDEX_UV=stale-file-binding\n", encoding="utf-8")
    host = shutil.which("pwsh") or shutil.which("powershell")
    assert host

    def quote(value: str | Path) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    functions = "\n".join(function(name, "ps1") for name in (
        "Get-IndexManagementPython", "Get-ActiveSlotPython", "Get-IndexPythonCacheArgs",
        "Invoke-WithEnvFile", "Ensure-EngineRunning", "Restart-EngineDaemon",
    )).replace("$PSScriptRoot", quote(scripts))
    harness = tmp_path / "engine-management.ps1"
    harness.write_text(f"""
$ErrorActionPreference='Stop'
. {quote(scripts / 'installer-engine.ps1')}
. {quote(scripts / 'versioned_runtime_native.ps1')}
{functions}
$InstallDir={quote(primary)};$EngineHome={quote(home)}
$EngineVenvPython={quote(python)};$EngineEnvFile={quote(env_file)}
$NoService=$false;$EngineTaskName='inert-engine'
$script:IndexObservedTasks=@{{}}
$WheelProfile={'$true' if provider == 'wheel' else '$false'}
$WheelUv={quote(uv)}
function Get-Command {{ param($Name,$CommandType,$ErrorAction); return $null }}
function Test-IndexStartAllowed {{ param($Name); return $true }}
function Get-RequiredRuntimeRole {{ return 'host' }}
function Test-EnginePort {{ return $true }}
function Write-EngineFiles {{}}
function Start-Sleep {{}}
function Write-Ok {{ param($Message); Write-Output $Message }}
function Write-Skip {{ param($Message); Write-Output $Message }}
function Write-Warn {{ param($Message); throw $Message }}
$before=$env:PATH
{'Restart-EngineDaemon' if action == 'restart' else 'Ensure-EngineRunning' + (' -RequireReady' if action == 'ensure' else '')}
if ($env:AGENT_INDEX_UV -cne 'caller-binding') {{ throw 'Caller UV was not restored' }}
if ($env:PATH -cne $before) {{ throw 'Management altered PATH' }}
""", encoding="utf-8-sig")
    before = {str(p.relative_to(slot)): p.read_bytes() for p in slot.rglob("*") if p.is_file()}
    started = time.monotonic()
    result = run_caller_owned(
        [host, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        timeout=30, input_text="", cwd=tmp_path, env={
            **os.environ, "PATH": os.defpath, "UV_OFFLINE": "1",
            "AGENT_INDEX_UV": "caller-binding", "AGENT_INDEX_ENGINE_HOME": str(home),
            "INDEX_TEST_CALLS": str(calls), "INDEX_TEST_ENGINE_PYTHON": str(python),
        }, max_stdout_bytes=65536, max_stderr_bytes=65536,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    records = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
    assert [record["args"] for record in records] == (
        [] if action == "warm" else
        [["engine", "stop"], ["engine", "start", "--strict"]] if action == "restart" else
        [["engine", "start", "--strict"]]
    )
    for record in records:
        assert Path(record["primary"]) == primary_slot
        assert record["uv"] == str(uv)
    assert before == {str(p.relative_to(slot)): p.read_bytes() for p in slot.rglob("*") if p.is_file()}
    record_property("index_native_engine_management", json.dumps({
        "provider": provider, "action": action, "bound_uv_on_path": False,
        "seconds": time.monotonic() - started, "service_started": False,
    }))
