"""Qualify the real task-launcher producer without touching ScheduledTasks."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SUPPORT = ("bootstrap-uv.ps1", "bootstrap-capture.ps1", "bootstrap-capture.exe")
pytestmark = pytest.mark.portfolio_tier("T3")
if sys.platform == "win32":
    NO_WINDOW = subprocess.CREATE_NO_WINDOW
else:
    NO_WINDOW = 0


def _function(name: str) -> str:
    source = (SCRIPTS / "install.ps1").read_text(encoding="utf-8-sig")
    start = source.index(f"function {name} {{")
    end = source.index("\n# Installer action entrypoint.", start)
    next_function = source.find("\nfunction ", start + 1, end)
    return source[start:(end if next_function == -1 else next_function)] + "\n"


def _quote(value: object) -> str:
    return "'" + str(value).replace("'", "''") + "'"


@dataclass(frozen=True)
class ServiceFixture:
    root: Path
    scripts: Path
    publish: Path
    environment: dict[str, str]
    managed_python: Path
    uv: Path


@pytest.fixture(scope="module")
def windows_service(tmp_path_factory: pytest.TempPathFactory) -> ServiceFixture:
    if os.name != "nt":
        pytest.skip("native Windows service ingress")
    uv = shutil.which("uv")
    assert uv, "explicitly prepare UV before the native service controls"
    folder = tmp_path_factory.mktemp("vault-service")
    root = folder / "vault space % dollar$ 'quoted'-\u03bb"
    scripts = folder / "payload/scripts"
    scripts.mkdir(parents=True)
    for name in SUPPORT:
        shutil.copyfile(SCRIPTS / name, scripts / name)
    tools = folder / "prepared-tools"
    tools.mkdir()
    bound_uv = tools / "chosen-uv.exe"
    shutil.copyfile(uv, bound_uv)
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() not in {
            "PYTHONHOME", "PYTHONPATH", "UV_CONFIG_FILE", "VIRTUAL_ENV", "CONDA_PREFIX",
        }
    }
    environment.update(UV_NO_CONFIG="1", UV_PYTHON_DOWNLOADS="never")
    prepared = subprocess.run(
        [uv, "python", "find", "--no-project", "--system", "--managed-python",
         "--no-python-downloads", "cpython@3.12.16"],
        env=environment, capture_output=True, text=True, timeout=15, creationflags=NO_WINDOW,
    )
    assert prepared.returncode == 0, prepared.stderr
    for version in ("1.0.0", "2.0.0"):
        slot = root / "versions" / version
        subprocess.run(
            [uv, "venv", "--no-project", "--python", prepared.stdout.strip(),
             "--no-python-downloads", str(slot)],
            env=environment, check=True, capture_output=True, text=True, timeout=15,
            creationflags=NO_WINDOW,
        )
        packages = slot / "Lib/site-packages"
        vault = packages / "agent_vault"
        vault.mkdir()
        (vault / "__init__.py").write_text("", encoding="utf-8")
        (vault / "service_arguments.py").write_text("", encoding="utf-8")
        (vault / "configuration.py").write_text(
            "def service_configuration_snapshot(project):\n"
            " return {'root':project, 'config':project+'/selected.json', 'native_default_owner':'1'}\n",
            encoding="utf-8",
        )
        (vault / "invocation.py").write_text(
            "def invocation_contract(): return {'capabilities':['native-default-owner-v1']}\n",
            encoding="utf-8",
        )
        (vault / "service.py").write_text(
            "import ctypes as ct\nfrom ctypes import wintypes as wt\nimport json,os,sys\n"
            "def parent_identity():\n"
            " k=ct.WinDLL('kernel32',use_last_error=True); n=ct.WinDLL('ntdll')\n"
            " k.OpenProcess.argtypes=[wt.DWORD,wt.BOOL,wt.DWORD]; k.OpenProcess.restype=wt.HANDLE\n"
            " k.CloseHandle.argtypes=[wt.HANDLE]; k.CloseHandle.restype=wt.BOOL\n"
            " k.QueryFullProcessImageNameW.argtypes=[wt.HANDLE,wt.DWORD,wt.LPWSTR,ct.POINTER(wt.DWORD)]\n"
            " k.QueryFullProcessImageNameW.restype=wt.BOOL\n"
            " n.NtQueryInformationProcess.argtypes=[wt.HANDLE,wt.ULONG,wt.LPVOID,wt.ULONG,wt.LPVOID]\n"
            " n.NtQueryInformationProcess.restype=wt.LONG\n"
            " handle=k.OpenProcess(0x1400,False,os.getppid())\n"
            " if not handle: raise ct.WinError(ct.get_last_error())\n"
            " try:\n"
            "  info=(ct.c_void_p*6)(); image=ct.create_unicode_buffer(32768); size=wt.DWORD(len(image))\n"
            "  status=n.NtQueryInformationProcess(handle,0,ct.byref(info),ct.sizeof(info),None)\n"
            "  if status: raise RuntimeError('parent query failed: '+str(status))\n"
            "  if not k.QueryFullProcessImageNameW(handle,0,image,ct.byref(size)): raise ct.WinError(ct.get_last_error())\n"
            "  return {'image':image.value,'parent':info[5]}\n"
            " finally:\n"
            "  if not k.CloseHandle(handle): raise ct.WinError(ct.get_last_error())\n"
            "print(json.dumps({'python':sys.executable,'base':sys._base_executable,\n"
            " 'prefix':sys.prefix,'pid':os.getpid(),'parent':os.getppid(),\n"
            " 'parent_identity':parent_identity(),\n"
            " 'argv':sys.argv[1:],'cwd':os.getcwd(),'stdin':sys.stdin.read(),\n"
            " 'cache':sys.pycache_prefix,'home':os.environ.get('AGENT_VAULT_HOME'),\n"
            " 'run':os.environ.get('AGENT_VAULT_RUN_DIR'),\n"
            " 'core':os.environ.get('AGENT_VAULT_CORE_RUN_DIR'),\n"
            " 'cache_dir':os.environ.get('AGENT_VAULT_CACHE_DIR'),\n"
            " 'socket':os.environ.get('AGENT_VAULT_SOCKET'),\n"
            " 'config':os.environ.get('AGENT_VAULT_CONFIG'),\n"
            " 'installation':os.environ.get('AGENT_VAULT_INSTALLATION_ID'),\n"
            " 'port':os.environ.get('AGENT_VAULT_PORT'),\n"
            " 'pythonhome':os.environ.get('PYTHONHOME'),'pythonpath':os.environ.get('PYTHONPATH')}))\n"
            "print('fixture worker stderr',file=sys.stderr)\n"
            "sys.exit(23)\n",
            encoding="utf-8",
        )
        cache = packages / "agent_procutil"
        cache.mkdir()
        (cache / "__init__.py").write_text("", encoding="utf-8")
        (cache / "python_cache.py").write_text(
            "import os\nfrom pathlib import Path\nPOLICY_VERSION=2\n"
            "def policy_arguments(root, *, runtime):\n"
            " Path(root,'python-probed').write_text(runtime,encoding='utf-8')\n"
            " return ['-X','pycache_prefix='+os.environ.get('FIXTURE_CACHE_PATH',str(Path(root,'cache space')))]\n",
            encoding="utf-8",
        )
    (root / "bin").mkdir()
    (root / "bin/resolve-runtime.ps1").write_text(
        "$version=[IO.File]::ReadAllText((Join-Path $env:AGENT_RT_ROOT 'current-version')).Trim()\n"
        "$AgentRtPy=Join-Path $env:AGENT_RT_ROOT ('versions\\'+$version+'\\Scripts\\python.exe')\n",
        encoding="utf-8-sig",
    )
    (root / "current-version").write_text("1.0.0", encoding="utf-8")
    publish = scripts / "publish.ps1"
    publish.write_text(
        "$ErrorActionPreference='Stop'; Set-StrictMode -Version 2\n"
        f"$InstallDir={_quote(root)}; $RunDir=Join-Path $InstallDir 'run'\n"
        "$TaskLauncher=Join-Path $InstallDir 'service.ps1'; $TaskName='FixtureVault'\n"
        "$SocketPath='fixture'; $PipePath='fixture'; $PidFile='fixture'; $LogFile='fixture'\n"
        "$installationId='fixture-installation'; $Action='update'; $NoService=$false\n"
        f"$LinkPython={_quote(root / 'versions/1.0.0/Scripts/python.exe')}\n"
        f"$WheelProfile='fixture'; $WheelUv={_quote(bound_uv)}\n"
        "function Write-Ok { param($Message) }\n"
        "function Write-Skip { param($Message) }\n"
        "function Write-Warn { param($Message) throw $Message }\n"
        "function Write-Fail { param($Message) throw $Message }\n"
        "function Get-WindowsScheduledTaskPolicy { 'preserve' }\n"
        "function Get-SchedulingPolicyTask { param($Policy) $null }\n"
        "function Test-LegacyVaultTask { throw 'no incumbent task' }\n"
        "function Register-ScheduledTask { throw 'task mutation forbidden' }\n"
        "function Set-ScheduledTask { throw 'task mutation forbidden' }\n"
        "function Start-ScheduledTask { throw 'task start forbidden' }\n"
        "function Stop-ScheduledTask { throw 'task stop forbidden' }\n"
        "function powershell.exe { $global:LASTEXITCODE=0 }\n"
        + _function("Get-VaultServiceConfiguration")
        + _function("Get-VaultLauncherBytes")
        + _function("Publish-RuntimeHelperFile")
        + _function("Publish-VaultServiceLauncher")
        + _function("Register-AgentVaultTask")
        + "\nRegister-AgentVaultTask\n",
        encoding="utf-8-sig",
    )
    project = folder / "configuration space"
    project.mkdir()
    environment["COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT"] = str(project)
    manager = folder / "no-python-no-uv"
    manager.mkdir()
    environment["PROBE_MANAGER_PATH"] = str(manager)
    environment["PROBE_AMBIENT_UV_MARKER"] = str(root / "ambient-uv-called")
    for name in ("uv", "python"):
        (manager / f"{name}.cmd").write_text(
            '@echo off\r\n> "%PROBE_AMBIENT_UV_MARKER%" echo called\r\nexit /b 94\r\n',
            encoding="ascii",
        )
    return ServiceFixture(root, scripts, publish, environment, Path(prepared.stdout.strip()), bound_uv)


@pytest.fixture(params=("powershell", "pwsh"))
def service_shell(request: pytest.FixtureRequest) -> str:
    host = shutil.which(str(request.param))
    assert host, f"native {request.param} is required"
    return host


def _run(host: str, script: Path, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-File", str(script)],
        env=environment, capture_output=True, text=True, encoding="utf-8", timeout=20,
        creationflags=NO_WINDOW,
    )


def _publish(fixture: ServiceFixture, host: str) -> Path:
    result = _run(host, fixture.publish, fixture.environment)
    assert result.returncode == 0, result.stderr
    for name in SUPPORT:
        assert (fixture.root / "bin" / name).read_bytes() == (fixture.scripts / name).read_bytes()
    return fixture.root / "service.ps1"


@pytest.mark.parametrize("selection", ("resolver", "fallback"))
def test_windows_vault_service_uses_prepared_uv_before_python(
    windows_service: ServiceFixture, service_shell: str, tmp_path: Path, selection: str,
    record_property: Callable[[str, object], None],
) -> None:
    fixture = windows_service
    launcher = _publish(fixture, service_shell)
    resolver = fixture.root / "bin/resolve-runtime.ps1"
    original = resolver.read_bytes()
    environment = dict(fixture.environment, PATH=fixture.environment["PROBE_MANAGER_PATH"],
                       PYTHONHOME="unusable-python-home", PYTHONPATH="unusable-python-path",
                       UV_PYTHON="unusable-python-selection", VIRTUAL_ENV="unusable-venv",
                       UV_CONFIG_FILE="unusable-uv-configuration",
                       FIXTURE_UV_CALLS=str(tmp_path / "uv-calls.jsonl"),
                       FIXTURE_CACHE_PATH=str(tmp_path / "cache space"))
    capture = fixture.root / "bin/bootstrap-capture.ps1"
    original_capture = capture.read_bytes()
    capture.write_text(
        capture.read_text(encoding="utf-8-sig") + """
Copy-Item Function:\\Invoke-BootstrapOwnedCapture Function:\\Invoke-FixtureOwnedCapture
function Invoke-BootstrapOwnedCapture {
    param([string]$FilePath, [string[]]$ArgList, [hashtable]$Environment,
        [int]$TimeoutMilliseconds, [int]$CleanupMilliseconds)
    [IO.File]::AppendAllText($env:FIXTURE_UV_CALLS,
        ((@{file=$FilePath; arguments=$ArgList} | ConvertTo-Json -Compress) + [Environment]::NewLine))
    Invoke-FixtureOwnedCapture @PSBoundParameters
}
""",
        encoding="utf-8-sig",
    )
    runner = tmp_path / "run.ps1"
    runner.write_text(
        f"[Console]::Error.WriteLine('manager-pid='+$PID)\n& {_quote(launcher)} "
        "'space value' 'dollar$; & literal'\nexit $LASTEXITCODE\n",
        encoding="utf-8-sig",
    )
    if selection == "fallback":
        resolver.unlink()
    samples = []
    try:
        for index, version in enumerate(("1.0.0", "2.0.0", "1.0.0", "2.0.0")):
            (fixture.root / "current-version").write_text(version, encoding="utf-8")
            started = time.monotonic()
            result = subprocess.run(
                [service_shell, "-NoProfile", "-NonInteractive", "-File", str(runner)],
                env=environment, input="worker stdin \u03bb\n", capture_output=True,
                text=True, encoding="utf-8", timeout=20, creationflags=NO_WINDOW,
            )
            samples.append(time.monotonic() - started)
            assert result.returncode == 23, result.stderr
            observed = json.loads(result.stdout)
            slot = fixture.root / "versions" / (version if selection == "resolver" else "1.0.0")
            assert Path(observed["python"]).samefile(slot / "Scripts/python.exe"), observed
            assert Path(observed["base"]).samefile(fixture.managed_python), observed
            assert Path(observed["prefix"]).samefile(slot), observed
            parent = int(result.stderr.split("manager-pid=")[1].splitlines()[0])
            assert observed["pid"] != parent, observed
            if observed["parent"] != parent:
                # Windows' venv redirector can own the managed Python worker.
                assert observed["parent_identity"]["parent"] == parent, observed
                assert Path(observed["parent_identity"]["image"]).samefile(
                    slot / "Scripts/python.exe",
                ), observed
            assert Path(observed["cwd"]) == Path.cwd()
            assert observed["stdin"] == "worker stdin \u03bb\n"
            assert observed["argv"] == [
                "--foreground", "--persistent", "--configuration-root",
                environment["COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT"], "--native-default-owner",
                "space value", "dollar$; & literal",
            ]
            assert observed["home"] == str(fixture.root)
            assert observed["config"] == environment["COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT"] + "/selected.json"
            assert observed["installation"] == "fixture-installation" and observed["port"] == "0"
            assert observed["pythonhome"] is None and observed["pythonpath"] is None
            assert Path(observed["cache"]) == tmp_path / "cache space"
            assert Path((fixture.root / "python-probed").read_text(encoding="utf-8")).samefile(
                slot / "Scripts/python.exe",
            ), observed
            assert "fixture worker stderr" in result.stderr
            assert not (fixture.root / "ambient-uv-called").exists()
            calls = [
                json.loads(line)
                for line in Path(environment["FIXTURE_UV_CALLS"]).read_text(encoding="utf-8").splitlines()
            ]
            assert len(calls) == index + 1
            assert Path(calls[-1]["file"]).samefile(fixture.uv)
            assert calls[-1]["arguments"] == [
                "python", "find", "--no-project", "--managed-python",
                "--no-python-downloads", str(slot / "Scripts/python.exe"),
            ]
        record_property("vault_windows_service_ingress", json.dumps({
            "status": "measured", "shell": Path(service_shell).stem.lower(),
            "selection": selection, "expected": 4, "completed": len(samples),
            "phases": ["cold", "cold", "warm", "warm"], "samples_seconds": samples,
            "selector_calls": len(calls), "network": "no-downloads",
            "cache_condition": "empty application bytecode cache, then repeated slots; OS cache uncontrolled",
            "tail_qualification": "insufficient samples",
        }))
    finally:
        resolver.write_bytes(original)
        capture.write_bytes(original_capture)
    if selection == "resolver":
        _assert_redirected_service(fixture, service_shell, tmp_path, launcher)


@pytest.mark.parametrize("missing", ("uv", "runtime", "bootstrap-uv.ps1", "bootstrap-capture.exe"))
def test_windows_vault_missing_preparation_refuses_before_python(
    windows_service: ServiceFixture, service_shell: str, missing: str,
) -> None:
    fixture = windows_service
    launcher = _publish(fixture, service_shell)
    (fixture.root / "current-version").write_text("1.0.0", encoding="utf-8")
    paths = {
        "uv": fixture.uv,
        "runtime": fixture.root / "versions/1.0.0/Scripts/python.exe",
    }
    path = paths.get(missing, fixture.root / "bin" / missing)
    held = path.with_name(path.name + ".held")
    probe = fixture.root / "python-probed"
    probe.unlink(missing_ok=True)
    path.rename(held)
    try:
        result = _run(
            service_shell, launcher,
            dict(fixture.environment, PATH=fixture.environment["PROBE_MANAGER_PATH"]),
        )
        assert result.returncode != 0
        assert not probe.exists() and not result.stdout.strip()
        assert not (fixture.root / "ambient-uv-called").exists()
    finally:
        held.rename(path)


def test_windows_vault_publication_is_atomic_and_idempotent(
    windows_service: ServiceFixture, service_shell: str, tmp_path: Path,
) -> None:
    fixture = windows_service
    launcher = _publish(fixture, service_shell)
    paths = [launcher, *(fixture.root / "bin" / name for name in SUPPORT)]
    before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
    _publish(fixture, service_shell)
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths} == before
    source = fixture.scripts / "bootstrap-capture.exe"
    held = source.with_suffix(".held")
    source.rename(held)
    try:
        result = _run(service_shell, fixture.publish, fixture.environment)
        assert result.returncode != 0
        assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths} == before
        assert set(fixture.root.glob(".service.ps1.*")) == set()
    finally:
        held.rename(source)
    _assert_launcher_only_publication(fixture, service_shell, tmp_path)


def _assert_launcher_only_publication(fixture: ServiceFixture, shell: str, tmp_path: Path) -> None:
    def exercise() -> None:
        windows_profile = tmp_path / "profile"
        stable = windows_profile / ".agent-vault"
        bin_dir = stable / "bin"
        selected = windows_profile / ".copilot-extensions/apps/agent-vault"
        slot = selected / "versions/2.0.0"
        portable_slot = fixture.root / "versions/2.0.0"
        selector = selected.parent.parent / "install-footprint"
        current = selected / "current-version"
        complete = slot / ".install-complete.json"
        launcher = stable / "service.ps1"
        resolver = bin_dir / "resolve-runtime.ps1"
        bin_dir.mkdir(parents=True)
        slot.parent.mkdir(parents=True)
        portable_slot.rename(slot)
        try:
            selector.write_text("new", encoding="ascii")
            current.write_text("2.0.0", encoding="ascii")
            complete.write_text(
                json.dumps({"version": "2.0.0", "completed_at": "fixture", "pid": 1}),
                encoding="ascii",
            )
            launcher.write_bytes(b"# stale fixture launcher\n")
            resolver.write_bytes(b"throw 'old resolver must not run'\n")
            original = {
                path: path.read_bytes() for path in (selector, current, complete, launcher, resolver)
            }
            scripts = tmp_path / "portable/plugins/agent-vault/scripts"
            scripts.mkdir(parents=True)
            for name in (*SUPPORT, "resolve-runtime.ps1", "install.ps1",
                         "installer-human-output.ps1", "versioned_runtime_native.ps1"):
                shutil.copyfile(SCRIPTS / name, scripts / name)
            engine = tmp_path / "portable/libs/installer-engine"
            engine.mkdir(parents=True)
            canonical_engine = SCRIPTS.parents[2] / "libs/installer-engine/installer-engine.ps1"
            shutil.copyfile(canonical_engine, engine / "installer-engine.ps1")
            original_installer = scripts / "install.ps1"
            race_installer = scripts / "race-install.ps1"
            source = original_installer.read_text(encoding="utf-8-sig")
            readback = "    $launcherHash = Get-VaultLauncherHash $TaskLauncher\n"
            assert source.count(readback) == 1
            race_installer.write_text(
                source.replace(
                    readback,
                    f"    [IO.File]::WriteAllText({_quote(current)}, '3.0.0')\n" + readback,
                ),
                encoding="utf-8-sig",
            )
            harness = tmp_path / "publish-only.ps1"
            hashes = {
                path: hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (launcher, resolver, fixture.uv)
            }
            harness.write_text(
                "$ErrorActionPreference='Stop'; Set-StrictMode -Version 2\n"
                "function Get-ScheduledTask { throw 'task query forbidden' }\n"
                "function Register-ScheduledTask { throw 'task mutation forbidden' }\n"
                "function Set-ScheduledTask { throw 'task mutation forbidden' }\n"
                "function Unregister-ScheduledTask { throw 'task mutation forbidden' }\n"
                "function Start-ScheduledTask { throw 'task start forbidden' }\n"
                "function Stop-ScheduledTask { throw 'task stop forbidden' }\n"
                "function global:Get-FileHash { throw 'hash cmdlet must not be imported' }\n"
                f"$oldHash='{hashes[launcher]}'\n"
                f"$installer = if ($env:FIXTURE_REFUSE -eq 'race') {{{_quote(race_installer)}}} "
                f"else {{{_quote(original_installer)}}}\n"
                "$expected = if ($env:FIXTURE_REFUSE -eq 'digest') {'0' * 64} else {$oldHash}\n"
                "if ($env:FIXTURE_LAUNCHER_HASH) {$expected=$env:FIXTURE_LAUNCHER_HASH}\n"
                f"$resolverHash='{hashes[resolver]}'\n"
                "if ($env:FIXTURE_RESOLVER_HASH) {$resolverHash=$env:FIXTURE_RESOLVER_HASH}\n"
                "$version = if ($env:FIXTURE_REFUSE -eq 'version') {'1.0.0'} else {'2.0.0'}\n"
                "$preview = @{DryRun = ($env:FIXTURE_REFUSE -eq 'preview')}\n"
                "& $installer -Action publish-service-launcher "
                "-ExpectedLauncherSha256 $expected -ExpectedResolverSha256 $resolverHash "
                f"-ExpectedServiceVersion $version -PreparedServiceUv {_quote(fixture.uv)} "
                f"-ExpectedServiceUvSha256 '{hashes[fixture.uv]}' @preview\n"
                "exit $LASTEXITCODE\n",
                encoding="utf-8-sig",
            )
            environment = dict(
                fixture.environment, PATH=fixture.environment["PROBE_MANAGER_PATH"],
                FIXTURE_REFUSE="digest", USERPROFILE=str(windows_profile), HOME=str(windows_profile),
            )
            for name in ("COPILOT_EXTENSIONS_CONTEXT", "AGENT_RT_FOLLOW", "AGENT_RT_ROOT",
                         "AGENT_VAULT_INSTALLATION_ID", "AGENT_VAULT_INSTALL_PROFILE",
                         "COPILOT_EXTENSIONS_HUMAN_UTF8", "COPILOT_PLUGIN_INSTALL_SMOKE"):
                environment.pop(name, None)
            result = _run(shell, harness, environment)
            assert result.returncode != 0
            assert "reviewed launcher or UV changed" in result.stderr
            assert all(path.read_bytes() == data for path, data in original.items())
            environment["FIXTURE_REFUSE"] = "version"
            result = _run(shell, harness, environment)
            assert result.returncode != 0
            assert all(path.read_bytes() == data for path, data in original.items())
            assert sorted(bin_dir.iterdir()) == [resolver]
            environment["FIXTURE_REFUSE"] = "preview"
            result = _run(shell, harness, environment)
            assert result.returncode == 0, result.stderr
            preview = json.loads(result.stdout)
            assert preview["State"] == "preview" and preview["ObservedVersion"] == "2.0.0"
            assert all(path.read_bytes() == data for path, data in original.items())
            assert sorted(bin_dir.iterdir()) == [resolver]
            assert not (stable / ".install.lock").exists()
            environment["FIXTURE_REFUSE"] = "race"
            result = _run(shell, harness, environment)
            assert result.returncode != 0
            assert "selection changed or could not be verified at readback" in result.stderr
            assert not result.stdout.strip()
            assert current.read_text(encoding="ascii") == "3.0.0"
            assert launcher.read_bytes() != original[launcher]
            for path in (current, launcher, resolver):
                path.write_bytes(original[path])
            environment.pop("FIXTURE_REFUSE")
            result = _run(shell, harness, environment)
            assert result.returncode == 0, result.stderr
            report = json.loads(result.stdout)
            assert report["State"] == "published" and report["ObservedVersion"] == "2.0.0"
            assert report["Schema"] == "agent-vault.windows-launcher-publication"
            assert report["Version"] == 1
            digest = hashlib.sha256(launcher.read_bytes()).hexdigest()
            assert digest == report["LauncherSha256"].lower()
            assert report["LauncherSha256"] == preview["LauncherSha256"]
            assert report["HelperSha256"] == preview["HelperSha256"]
            assert all(path.read_bytes() == original[path] for path in (selector, current, complete))
            assert all((bin_dir / name).read_bytes() == (SCRIPTS / name).read_bytes()
                       for name in ("resolve-runtime.ps1", *SUPPORT))
            assert not (stable / "run").exists() and not (selected / "run").exists()
            assert not (stable / "cache").exists() and not (selected / "cache").exists()
            canonical_bytes = launcher.read_bytes()
            launcher.write_bytes(canonical_bytes.decode("utf-8-sig").encode("utf-8"))
            differently_encoded = launcher.read_bytes()
            assert differently_encoded != canonical_bytes
            environment.update(
                FIXTURE_LAUNCHER_HASH=hashlib.sha256(differently_encoded).hexdigest(),
                FIXTURE_RESOLVER_HASH=hashlib.sha256(resolver.read_bytes()).hexdigest(),
                FIXTURE_REFUSE="preview",
            )
            result = _run(shell, harness, environment)
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout)["LauncherSha256"] == report["LauncherSha256"]
            assert launcher.read_bytes() == differently_encoded
            environment.pop("FIXTURE_REFUSE")
            result = _run(shell, harness, environment)
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout)["LauncherSha256"] == report["LauncherSha256"]
            assert launcher.read_bytes() == canonical_bytes
            current.write_text("3.0.0", encoding="ascii")
            missing = _run(shell, launcher, environment)
            assert missing.returncode != 0 and not missing.stdout.strip()
            assert not (stable / "run").exists() and not (selected / "run").exists()
        finally:
            slot.rename(portable_slot)
    exercise()


def _assert_redirected_service(
    fixture: ServiceFixture, service_shell: str, tmp_path: Path, launcher: Path,
) -> None:
    stable = fixture.root / "versions/2.0.0"
    selected = tmp_path / "suite/apps/agent-vault"
    slot = selected / "versions/2.0.0"
    slot.parent.mkdir(parents=True)
    stable.rename(slot)
    resolver = fixture.root / "bin/resolve-runtime.ps1"
    original = resolver.read_bytes()
    runner = tmp_path / "run-redirected.ps1"
    runner.write_text(f"& {_quote(launcher)}\nexit $LASTEXITCODE\n", encoding="utf-8-sig")
    environment = dict(
        fixture.environment, PATH=fixture.environment["PROBE_MANAGER_PATH"],
        FIXTURE_CACHE_PATH=str(tmp_path / "bytecode"),
    )
    try:
        interpreter = slot / "Scripts/python.exe"
        resolver.write_text(
            f"$env:AGENT_RT_ROOT={_quote(selected)}\n$AgentRtPy={_quote(interpreter)}\n",
            encoding="utf-8-sig",
        )
        result = _run(service_shell, runner, environment)
        assert result.returncode == 23, result.stderr
        observed = json.loads(result.stdout)
        assert Path(observed["python"]).samefile(interpreter)
        assert observed["home"] == str(selected)
        assert Path(observed["run"]) == selected / "run"
        assert Path(observed["core"]) == selected / "core"
        assert Path(observed["cache_dir"]) == selected / "cache"
        assert Path(observed["socket"]) == selected / "run/agent-vault.sock"
        assert observed["installation"] is None
        resolver.write_text(
            f"$env:AGENT_RT_ROOT={_quote(selected)}\n$AgentRtPy=$null\n", encoding="utf-8-sig",
        )
        refused = _run(service_shell, runner, environment)
        assert refused.returncode != 0
        assert "Selected Vault runtime is unavailable" in refused.stderr
        assert not refused.stdout.strip()
    finally:
        resolver.write_bytes(original)
        slot.rename(stable)
