"""POSIX installer regressions for the agent-logger binstub."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import sysconfig
import time
import venv
import zipfile
from importlib import metadata
from pathlib import Path
from typing import Any, Callable

import pytest

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_INSTALL_SH = _PLUGIN_ROOT / "scripts" / "install.sh"
_INSTALL_PS1 = _PLUGIN_ROOT / "scripts" / "install.ps1"
_LOGGER_SYNC_PS1 = _PLUGIN_ROOT / "scripts" / "logger-sync.ps1"
_COMMANDS = (
    "agent-logger",
    "collate-session",
    "read-session-digest",
    "prepare-session-log",
    "ramp-up-session",
    "session-sync",
)
_HARNESS_TIMEOUT_SECONDS = 20
# Cold native payload copies need fixture headroom, not a larger installer deadline.
_STAMP_TIMEOUT_SECONDS = 90 if os.name == "nt" else 60
_NO_WINDOW = int(vars(subprocess).get("CREATE_NO_WINDOW", 0))


def _base_executable() -> str:
    return str(vars(sys)["_base_executable"])


def test_offline_uv_records_archive_origin_and_rejects_editable(tmp_path: Path) -> None:
    env = _isolated_install_env(tmp_path / "home")
    _offline_uv(tmp_path, env)
    uv = shutil.which("uv", path=env["PATH"])
    assert uv is not None
    runtime = tmp_path / "runtime"
    venv.EnvBuilder(with_pip=False, symlinks=False).create(runtime)
    python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    wheel = tmp_path / "fixture-1.0-py3-none-any.whl"
    files = {
        "fixture-1.0.dist-info/METADATA": b"Metadata-Version: 2.1\nName: fixture\nVersion: 1.0\n",
        "fixture-1.0.dist-info/WHEEL": (
            b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        "fixture.py": b"VALUE = 1\n",
    }
    with zipfile.ZipFile(wheel, "w") as archive:
        records = []
        for name, content in files.items():
            archive.writestr(name, content)
            content_hash = base64.urlsafe_b64encode(
                hashlib.sha256(content).digest(),
            ).rstrip(b"=").decode()
            records.append(f"{name},sha256={content_hash},{len(content)}")
        records.append("fixture-1.0.dist-info/RECORD,,")
        archive.writestr(
            "fixture-1.0.dist-info/RECORD", "\n".join(records) + "\n",
        )
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    url = wheel.as_uri() + "#sha256=" + digest
    command = [
        uv, "pip", "install", "--python", str(python), "--reinstall",
        "--exclude-newer", "2000-01-01T00:00:00Z", "fixture @ " + url,
    ]
    options: dict[str, Any] = dict(
        env=env, capture_output=True, text=True, timeout=20,
        creationflags=_NO_WINDOW if os.name == "nt" else 0,
    )
    installed = subprocess.run(command, **options)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    observed = subprocess.run(
        [
            str(python), "-I", "-c",
            "import importlib.metadata; print(importlib.metadata.distribution('fixture')"
            ".read_text('direct_url.json'))",
        ],
        **options,
    )
    assert observed.returncode == 0, observed.stdout + observed.stderr
    assert json.loads(observed.stdout) == {
        "url": url, "archive_info": {"hashes": {"sha256": digest}},
    }
    for unsupported in ("--no-editable", "--editable"):
        refused = subprocess.run([*command, unsupported], **options)
        assert refused.returncode != 0
    site = (
        runtime / "Lib" / "site-packages" if os.name == "nt"
        else runtime / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    )
    shutil.copytree(tmp_path / "offline-uv" / "setuptools", site, dirs_exist_ok=True)
    project = tmp_path / "build-project"
    source = project / "src" / "built_fixture"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    manifest = project / "pyproject.toml"
    manifest.write_text(
        '[project]\nname="built-fixture"\nversion="1.0"\ndependencies=[]\n',
        encoding="utf-8",
    )
    destination = tmp_path / "built-wheels"
    build_command = [
        uv, "build", "--wheel", "--no-build-isolation", "--no-sources", "--offline",
        "--python", str(python), "--out-dir", str(destination), str(project),
    ]
    built = subprocess.run(build_command, **options)
    assert built.returncode == 0, built.stdout + built.stderr
    with zipfile.ZipFile(destination / "built_fixture-1.0-py3-none-any.whl") as archive:
        assert archive.read("built_fixture/__init__.py") == (source / "__init__.py").read_bytes()
    calls = tmp_path / "offline-uv" / "installs.jsonl"
    completed_builds = [json.loads(line) for line in calls.read_text().splitlines()
                        if json.loads(line)[:1] == ["build"]]
    assert completed_builds == [build_command[1:]]
    before_failure = calls.read_bytes()
    manifest.unlink()
    failed = subprocess.run(build_command, **options)
    assert failed.returncode != 0
    assert calls.read_bytes() == before_failure


def _offline_uv(tmp_path: Path, env: dict[str, str]) -> Path:
    """Emulate UV's package effects offline, not runtime construction or health."""
    fixture = tmp_path / "offline-uv"
    fixture.mkdir()
    for name in ("PyYAML",):
        distribution = metadata.distribution(name)
        target = fixture / name
        for file in distribution.files or ():
            if ".." in file.parts or file.suffix == ".pyc":
                continue
            source = Path(str(distribution.locate_file(file)))
            if source.is_file():
                destination = target / file
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, destination)
        assert any(target.rglob("METADATA")), name
    # Reuse the source-constructor's test backend; package resolution stays offline.
    build_info = fixture / "setuptools" / "setuptools-83.0.0.dist-info"
    build_info.mkdir(parents=True)
    (build_info / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: setuptools\nVersion: 83.0.0\n",
        encoding="utf-8",
    )
    backend = fixture / "setuptools" / "setuptools"
    backend.mkdir()
    (backend / "__init__.py").write_text("", encoding="utf-8")
    shutil.copyfile(
        _PLUGIN_ROOT.parents[1] / "tools" / "fixtures" / "source-runtime-backend.py",
        backend / "build_meta.py",
    )
    calls = fixture / "installs.jsonl"
    driver = fixture / "driver.py"
    driver.write_text(
        f"""#!{_base_executable()}
import json
import hashlib
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tomllib
import venv
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

fixture = Path({str(fixture)!r})
root = Path({str(tmp_path)!r})
args = sys.argv[1:]
if args == ['--version']:
    print('uv 0.12.5 (offline test fixture)')
    raise SystemExit(0)
if args[:2] == ['cache', 'dir']:
    assert args[2:] == [] or len(args) == 4 and args[2] == '--cache-dir', args
    cache = Path(args[3]) if len(args) == 4 else fixture / 'cache'
    assert cache.resolve().is_relative_to(root.resolve())
    cache.mkdir(parents=True, exist_ok=True)
    print(cache)
    raise SystemExit(0)
if args[:1] == ['build']:
    assert args[:6] == ['build', '--wheel', '--no-build-isolation', '--no-sources', '--offline', '--python'], args
    assert len(args) == 10 and args[7] == '--out-dir', args
    python, output, project = Path(args[6]), Path(args[8]), Path(args[9])
    assert all(path.resolve().is_relative_to(root.resolve()) for path in (python, output, project))
    output.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [str(python), '-I', '-B', '-c',
         'import setuptools.build_meta as backend; print(backend.build_wheel(' + repr(str(output)) + '))'],
        cwd=project, capture_output=True, text=True, check=True, timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
    )
    with (fixture / 'installs.jsonl').open('a') as log:
        log.write(json.dumps(args) + '\\n')
    print(result.stdout, end='')
    raise SystemExit(0)
if args[:1] == ['venv']:
    target = Path(args[1])
    assert target.resolve().is_relative_to(root.resolve())
    managed = os.environ.get('UV_PYTHON_INSTALL_DIR')
    if sys.platform == 'linux' and managed:
        base = Path(managed)
        assert base.resolve().is_relative_to(root.resolve())
        executable = base / 'bin' / 'python'
        executable.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sys._base_executable, executable)
        for name in ('python3', 'python' + str(sys.version_info.major) + '.' + str(sys.version_info.minor)):
            alias = executable.with_name(name)
            if not alias.exists():
                alias.symlink_to(executable.name)
        library = base / 'lib'
        stdlib = Path(sysconfig.get_path('stdlib'))
        shutil.copytree(
            stdlib, library / stdlib.name, dirs_exist_ok=True,
            ignore=shutil.ignore_patterns('site-packages', 'dist-packages', '__pycache__'),
        )
        for shared in Path(sysconfig.get_config_var('LIBDIR')).glob('libpython*.so*'):
            shutil.copy2(shared, library / shared.name)
        subprocess.run(
            [str(executable), '-I', '-m', 'venv', '--without-pip', '--symlinks', str(target)],
            check=True, timeout=60,
        )
    else:
        venv.EnvBuilder(with_pip=False, symlinks=False).create(target)
    raise SystemExit(0)
assert args[:2] == ['pip', 'install'], args
assert '--no-editable' not in args and '--editable' not in args, args
if '--show-settings' in args:
    assert not any(a == '--quiet' or re.fullmatch('-q+', a) for a in args)
    print('''PipInstallSettings {{ settings: PipSettings {{
    index_locations: IndexLocations {{ indexes: [], flat_index: [], }},
    exclude_newer: ExcludeNewer {{ global: None, package: ExcludeNewerPackage({{}}), }},
}}, }}''')
    raise SystemExit(0)
wheel_arguments = [arg for arg in args if ' @ file:' in arg]
build_tools = '--only-binary' in args
assert '--reinstall' in args or build_tools or wheel_arguments, args
assert '--no-deps' not in args and '--no-build-isolation' not in args
cutoff = datetime.fromisoformat(args[args.index('--exclude-newer') + 1].replace('Z', '+00:00'))
assert cutoff <= datetime.now(timezone.utc) - timedelta(days=7)
python = Path(args[args.index('--python') + 1])
assert python.resolve().is_relative_to(root.resolve())
result = subprocess.run(
    [str(python), '-I', '-c', 'import sysconfig; print(sysconfig.get_paths()["purelib"])'],
    capture_output=True, text=True, check=True, timeout=20,
    creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
)
site = Path(result.stdout.strip())
assert site.resolve().is_relative_to(root.resolve())

def install_local(project, installed):
    project = project.resolve()
    assert project.resolve().is_relative_to(root.resolve())
    if project in installed:
        return
    installed.add(project)
    data = tomllib.loads((project / 'pyproject.toml').read_text())
    metadata = data['project']
    local_sources = data.get('tool', {{}}).get('uv', {{}}).get('sources', {{}})
    for requirement in metadata.get('dependencies', []):
        match = re.match(r'[A-Za-z0-9][A-Za-z0-9._-]*', requirement)
        assert match is not None, requirement
        dependency = local_sources.get(match.group())
        if dependency is not None:
            assert isinstance(dependency, dict) and isinstance(dependency.get('path'), str)
            install_local(project / dependency['path'], installed)
    name = metadata['name']
    version = metadata['version']
    source = project / 'src'
    assert source.is_dir()
    info = site / (name.replace('-', '_') + '-' + version + '.dist-info')
    info.mkdir(exist_ok=True)
    (info / 'METADATA').write_text('Metadata-Version: 2.1\\nName: ' + name + '\\nVersion: ' + version + '\\n')
    (info / 'direct_url.json').write_text(json.dumps({{'url': project.as_uri(), 'dir_info': {{'editable': False}}}}))
    shutil.copytree(source, site, dirs_exist_ok=True, ignore=shutil.ignore_patterns('__pycache__'))
    if name == 'agent-logger' and os.name != 'nt':
        launcher = python.parent / 'agent-logger'
        launcher.write_text('#!' + str(python) + '\\nfrom agent_logger.__main__ import main\\nraise SystemExit(main())\\n')
        launcher.chmod(0o755)

setuptools_arguments = [arg for arg in args if re.fullmatch(r'setuptools>=\\d+(?:\\.\\d+)*', arg)]
sources = [Path(a) for a in args if (Path(a) / 'pyproject.toml').is_file()]
assert setuptools_arguments or 'pyyaml>=6.0' in args or sources or wheel_arguments, args
if setuptools_arguments:
    if build_tools:
        assert args[args.index('--only-binary') + 1] == ':all:'
        assert args[args.index('--link-mode') + 1] == 'copy'
    else:
        assert '--quiet' in args
    shutil.copytree(fixture / 'setuptools', site, dirs_exist_ok=True)
if 'pyyaml>=6.0' in args:
    assert '--quiet' in args
    shutil.copytree(fixture / 'PyYAML', site, dirs_exist_ok=True)
if sources or wheel_arguments:
    for requirement in wheel_arguments:
        origin = urlsplit(requirement.split(' @ ', 1)[1])
        assert origin.scheme == 'file' and not origin.netloc
        path = unquote(origin.path)
        archive = Path(path[1:] if os.name == 'nt' and re.match(r'/[A-Za-z]:', path) else path)
        assert archive.resolve().is_relative_to(root.resolve())
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        assert origin.fragment == 'sha256=' + digest
        with zipfile.ZipFile(archive) as wheel:
            assert all((site / name).resolve().is_relative_to(site.resolve()) for name in wheel.namelist())
            info = next(name.rsplit('/', 1)[0] for name in wheel.namelist() if name.endswith('.dist-info/METADATA'))
            wheel.extractall(site)
        (site / info / 'direct_url.json').write_text(json.dumps({{
            'url': urlunsplit(origin),
            'archive_info': {{'hashes': {{'sha256': digest}}}},
        }}))
    names = {{tomllib.loads((p / 'pyproject.toml').read_text())['project']['name'] for p in sources}}
    if names == {{'agent-procutil', 'agent-single-instance-lease', 'agent-update-driver'}}:
        assert len(sources) == 3 and '--no-editable' not in args and '--link-mode' in args
        assert args[args.index('--link-mode') + 1] == 'copy'
    elif 'agent-logger' in names:
        expected = {{'agent-configuration-layers', 'agent-config-migrate', 'agent-procutil', 'agent-single-instance-lease',
                    'agent-update-driver', 'agent-dropin-registry', 'agent-plugin-resolve',
                    'agent-plugin-activation', 'agent-logger'}}
        assert names == expected and len(sources) == 9 and '--no-editable' not in args, args
        assert {{args[i + 1] for i, arg in enumerate(args) if arg == '--reinstall-package'}} == expected
        assert (site / 'setuptools-83.0.0.dist-info').is_dir()
        assert (site / 'yaml').is_dir()
    elif not wheel_arguments:
        assert len(sources) == 1 and '--quiet' in args, args
    installed = set()
    for project in sources:
        install_local(project, installed)
with (fixture / 'installs.jsonl').open('a') as log:
    log.write(json.dumps(args) + '\\n')
""",
        encoding="utf-8",
    )
    if os.name == "nt":
        # A batch wrapper would interpret `>` in version requirements as
        # redirection before Python receives the install/probe arguments.
        command = fixture / "uv.exe"
        launcher = fixture / "launcher.cs"
        launcher.write_text(
            r"""
using System;
using System.Diagnostics;
using System.Linq;
class Launcher {
    static string Quote(string value) {
        return "\"" + value.Replace("\"", "\\\"") + "\"";
    }
    static int Main(string[] args) {
        var info = new ProcessStartInfo(@"__PYTHON__",
            String.Join(" ", new[] { @"__DRIVER__" }.Concat(args).Select(Quote)));
        info.UseShellExecute = false;
        info.CreateNoWindow = true;
        info.RedirectStandardOutput = true;
        info.RedirectStandardError = true;
        using (var process = Process.Start(info)) {
            var output = process.StandardOutput.ReadToEndAsync();
            var error = process.StandardError.ReadToEndAsync();
            process.WaitForExit();
            Console.Out.Write(output.Result);
            Console.Error.Write(error.Result);
            return process.ExitCode;
        }
    }
}
""".replace("__PYTHON__", _base_executable().replace('"', '""'))
            .replace("__DRIVER__", str(driver).replace('"', '""')),
            encoding="utf-8",
        )
        compiler_shell = shutil.which("powershell.exe")
        assert compiler_shell is not None
        subprocess.run(
            [compiler_shell, "-NoProfile", "-Command",
             f"Add-Type -Path '{launcher}' -OutputAssembly '{command}' "
             "-OutputType ConsoleApplication"],
            env=env, capture_output=True, text=True, check=True, timeout=20,
        )
    else:
        command = fixture / "uv"
        shutil.copyfile(driver, command)
        command.chmod(0o755)
    env["PATH"] = f"{fixture}{os.pathsep}{env['PATH']}"
    env["UV_PYTHON_INSTALL_DIR"] = str(fixture / "python")
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        assert shell is not None
        selected = subprocess.run(
            [shell, "-NoProfile", "-Command",
             "(Get-Command uv -CommandType Application | Select-Object -First 1).Source"],
            env=env, capture_output=True, text=True, check=True, timeout=20,
        )
        assert Path(selected.stdout.strip()) == command, "installer must select offline UV"
    probe = subprocess.run(
        [str(command), "pip", "install", "--show-settings", "setuptools>=83.0.0"],
        env=env, capture_output=True, text=True, check=True, timeout=20,
    )
    assert probe.stdout.startswith("PipInstallSettings {")
    assert not calls.exists()
    return calls


@pytest.mark.skipif(sys.platform != "linux", reason="Linux private acquisition layout")
@pytest.mark.parametrize("foundation", [False, True])
def test_offline_uv_provides_private_interpreter_layout(tmp_path: Path, foundation: bool) -> None:
    env = _isolated_install_env(tmp_path / "home")
    env["UV_PYTHON_INSTALL_DIR"] = str(tmp_path.parent / "must-not-use-inherited-base")
    _offline_uv(tmp_path, env)
    assert Path(env["UV_PYTHON_INSTALL_DIR"]).is_relative_to(tmp_path)
    if foundation:
        env["UV_PYTHON_INSTALL_DIR"] = str(tmp_path / "bootstrap" / "python")
    managed = Path(env["UV_PYTHON_INSTALL_DIR"])
    command = shutil.which("uv", path=env["PATH"])
    assert command is not None
    target = tmp_path / "venv"
    subprocess.run(
        [command, "venv", str(target), "--python", "3.11"],
        env=env, capture_output=True, text=True, check=True, timeout=60,
    )
    assert (target / "bin" / "python").resolve().is_relative_to(managed)
    for executable in (target / "bin" / "python", managed / "bin" / "python3"):
        result = subprocess.run(
            [str(executable), "-I", "-c",
             "import json,sys; print(json.dumps(sys.base_prefix))"],
            env=env, capture_output=True, text=True, check=True, timeout=20,
        )
        assert Path(json.loads(result.stdout)) == managed


@pytest.mark.skipif(sys.platform != "linux", reason="Native Linux interpreter custody")
def test_install_fixture_preserves_daemon_interpreter_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    unsafe = tmp_path / "writable-python"
    shutil.copyfile(_base_executable(), unsafe)
    unsafe.chmod(0o777)
    monkeypatch.setattr(sys, "_base_executable", str(unsafe))
    monkeypatch.setenv("COPILOT_EXTENSIONS_DAEMON_PYTHON", str(unsafe))
    env = _isolated_install_env(tmp_path / "home")
    assert Path(env["COPILOT_EXTENSIONS_DAEMON_PYTHON"]).resolve() != unsafe.resolve()
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", '. "$1"; _di_lifecycle check',
         "custody-proof", str(_PLUGIN_ROOT / "scripts" / "daemon_instances.sh")],
        env=env, capture_output=True, text=True, check=False, timeout=20,
    )
    assert result.returncode == 0, result.stderr


def _assert_complete_runtime(home: Path) -> None:
    root = home / ".agent-logger"
    version = (root / "current-version").read_text(encoding="utf-8").strip()
    slot = root / "versions" / version
    marker = json.loads((slot / ".install-complete.json").read_text(encoding="utf-8"))
    assert marker["version"] == version
    assert re.fullmatch(r"[0-9a-f]{64}", marker["payload_hash"])
    assert (slot / "pyvenv.cfg").is_file()
    assert not (root / ".venv").exists(), "runtime selection is marker-only"
    python = slot / "Scripts" / "python.exe" if os.name == "nt" else slot / "bin" / "python"
    assert python.is_file()


def _isolated_install_env(home: Path) -> dict[str, str]:
    """Mirror the runner's containment roots for direct installer subprocesses."""
    env = os.environ.copy()
    roots = {
        "HOME": home,
        "USERPROFILE": home,
        "APPDATA": home / "AppData" / "Roaming",
        "LOCALAPPDATA": home / "AppData" / "Local",
        "PROGRAMDATA": home / "ProgramData",
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_CACHE_HOME": home / ".cache",
        "XDG_DATA_HOME": home / ".local" / "share",
        "XDG_STATE_HOME": home / ".local" / "state",
        "XDG_RUNTIME_DIR": home / "run",
        "TEMP": home / "tmp",
        "TMP": home / "tmp",
        "TMPDIR": home / "tmp",
        "COPILOT_HOME": home / ".copilot",
        "AGENT_HOME": home,
        "AGENT_LOGGER_HOME": home / ".agent-logger",
    }
    for path in roots.values():
        path.mkdir(parents=True, exist_ok=True)
    env.update({name: str(path) for name, path in roots.items()})
    env["COPILOT_PLUGIN_INSTALL_STAGED"] = "1"
    if sys.platform == "linux" and env.get("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT"):
        lifecycle = home / "lifecycle-python"
        venv.EnvBuilder(with_pip=False, symlinks=False).create(lifecycle)
        interpreter = lifecycle / "bin/python"
        interpreter.chmod(0o700)
        env["COPILOT_EXTENSIONS_DAEMON_PYTHON"] = str(interpreter)
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(name, None)
    if sys.platform == "linux":
        candidates = (
            env.get("COPILOT_EXTENSIONS_DAEMON_PYTHON"),
            _base_executable(),
            shutil.which("python3", path=os.defpath),
        )
        diagnostics = []
        for candidate in dict.fromkeys(filter(None, candidates)):
            probe = subprocess.run(
                ["bash", "--noprofile", "--norc", "-c",
                 '. "$1"; _di_lifecycle check >/dev/null && _di_python',
                 "fixture-interpreter", str(_PLUGIN_ROOT / "scripts" / "daemon_instances.sh")],
                env={**env, "COPILOT_EXTENSIONS_DAEMON_PYTHON": candidate},
                capture_output=True, text=True, check=False, timeout=20,
            )
            if probe.returncode == 0:
                env["COPILOT_EXTENSIONS_DAEMON_PYTHON"] = probe.stdout.strip()
                break
            diagnostics.append(probe.stderr.strip())
        else:
            raise RuntimeError("No custody-qualified daemon test interpreter: " + "; ".join(diagnostics))
    return env


def _stage_payload(tmp_path: Path) -> Path:
    payload = tmp_path / "plugins" / "agent-logger"
    payload.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        _PLUGIN_ROOT,
        payload,
        ignore=shutil.ignore_patterns(
            ".git",
            ".venv",
            "__pycache__",
            ".pytest_cache",
            "tests",
        ),
    )
    staged_libs = tmp_path / "libs"
    staged_libs.mkdir(parents=True, exist_ok=True)
    for lib in (
        "installer-engine",
        "versioned-runtime",
        "configuration-layers",
        "config-migrate",
        "agent-procutil",
        "zdd",
        "dropin-registry",
        "plugin-resolve",
        "single-instance-lease",
        "update-driver",
        "plugin-activation",
    ):
        shutil.copytree(_PLUGIN_ROOT.parents[1] / "libs" / lib, staged_libs / lib)
    return payload


def _legacy_uninstall_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, dict[str, str], dict[str, Any], Path, Any]:
    payload = _stage_payload(tmp_path)
    home = tmp_path / "home"
    env = _isolated_install_env(home)
    env.pop("COPILOT_PLUGIN_STAGED_FROM", None)
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    catalog = tmp_path / ".github" / "plugin" / "marketplace.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(json.dumps({
        "name": "fixture",
        "plugins": [{"name": "agent-logger", "source": "./plugins/agent-logger"}],
    }), encoding="utf-8")
    (home / ".copilot" / "settings.json").write_text(json.dumps({
        "extraKnownMarketplaces": {
            "fixture": {"source": {"source": "directory", "path": str(tmp_path)}},
        },
    }), encoding="utf-8")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    for key in ("COPILOT_PLUGIN_STAGED_FROM", "COPILOT_EXTENSIONS_CONTEXT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(home)
    root = home / ".agent-logger"
    (root / "versions").mkdir()
    manifest = root / "deploy-manifest.json"
    manifest.write_text(json.dumps({
        "schema_version": 3, "service": "agent-logger",
        "source": {"plugin": "agent-logger", "kind": "local", "path": str(payload)},
    }), encoding="utf-8")
    config = root / "config.yaml"
    config.write_bytes(b"preserved configuration\n")
    data = root / "session-state"
    data.mkdir()
    (data / "sentinel").write_bytes(b"preserved session data\n")
    cache = root / "cache" / "python"
    cache.mkdir(parents=True)
    (cache / "sentinel").write_bytes(b"preserved cache\n")
    guard = runpy.run_path(str(payload / "scripts" / "uninstall_guard.py"))
    inventory = guard["_load"]("_logger_test_inventory", "installer_engine_uninstall.py")
    commands = inventory._load(inventory._dependency(payload, "installer_engine_commands.py"))
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    templates = commands._templates(payload, root, "agent-logger", home=home)
    return payload, root, env, guard, local_bin, templates


def test_legacy_uninstall_guard_uses_teardown_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload, root, _, guard, local_bin, _ = _legacy_uninstall_fixture(tmp_path, monkeypatch)
    foreign = local_bin / ("session-sync.ps1" if os.name == "nt" else "session-sync")
    foreign.write_bytes(b"foreign command\n")
    before = (root / "deploy-manifest.json").read_bytes()
    binding = guard["_load"]("_logger_test_binding", "command_binding.py")
    primitive = binding._load_primitive(payload)
    with pytest.raises(binding.CommandOwnershipConflict, match="Unrecognized global commands"):
        binding.publish_legacy_binding(
            primitive, payload_root=payload, plugin_id="agent-logger",
            legacy_root=root, project_root=Path.cwd(),
            mode_arguments={"os_profile": root.parent},
        )
    _, receipt = guard["validate"](root)
    assert receipt["pluginId"] == "agent-logger"
    assert (root / "deploy-manifest.json").read_bytes() == before
    assert foreign.read_bytes() == b"foreign command\n"


@pytest.mark.parametrize("ownership", ["foreign", "malformed", "unknown"])
def test_legacy_uninstall_guard_preserves_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ownership: str,
) -> None:
    _, root, _, guard, _, _ = _legacy_uninstall_fixture(tmp_path, monkeypatch)
    manifest = root / "deploy-manifest.json"
    if ownership == "foreign":
        manifest.write_text('{"schema_version":3,"service":"other-product"}', encoding="utf-8")
    elif ownership == "malformed":
        manifest.write_text("{broken", encoding="utf-8")
    else:
        manifest.unlink()
    before = manifest.read_bytes() if manifest.exists() else None
    with pytest.raises((RuntimeError, ValueError, OSError)):
        guard["validate"](root)
    assert (manifest.read_bytes() if manifest.exists() else None) == before
    assert (root / "versions").is_dir()


@pytest.mark.parametrize("native", ["ps1", "sh"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_native_uninstall_removes_only_owned_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: str, dry_run: bool,
) -> None:
    payload, root, env, _, local_bin, templates = _legacy_uninstall_fixture(tmp_path, monkeypatch)
    suffixes = (".ps1", ".cmd") if native == "ps1" else ("",)
    owned = ["agent-logger" + suffix for suffix in suffixes]
    foreign = ["session-sync" + suffix for suffix in suffixes]
    # An exact cmd delegate alone is not owned when its PowerShell peer is foreign.
    if native == "ps1":
        foreign += ["collate-session.ps1", "collate-session.cmd"]
    for name in owned:
        (local_bin / name).write_text(templates[name][0], encoding="utf-8")
    for name in foreign:
        text = templates[name][0] if name == "collate-session.cmd" else "foreign command\n"
        (local_bin / name).write_text(text, encoding="utf-8")
    original = {name: (local_bin / name).read_bytes() for name in owned + foreign}
    manifest = (root / "deploy-manifest.json").read_bytes()
    installer = (payload / "scripts" / ("install." + native)).read_text(encoding="utf-8")
    if native == "ps1":
        shell = shutil.which("pwsh") or shutil.which("powershell")
        if shell is None:
            pytest.skip("Native PowerShell unavailable")
        branch = installer.split("    'uninstall' {", 1)[1]
        policy = branch[branch.index("        if ($publishGlobalBinstubs) {"):]
        policy = policy.split("\n        if ($DryRun) {", 1)[0]
        def quote(value: object) -> str:
            return "'" + str(value).replace("'", "''") + "'"
        script = (
            "$ErrorActionPreference='Stop'\n"
            f". {quote(payload / 'scripts' / 'versioned_runtime_native.ps1')}\n"
            f"$uninstallPython={quote(sys.executable)}\n"
            f"$uninstallGuardArgs=@('-I','-B',{quote(payload / 'scripts' / 'uninstall_guard.py')},"
            f"'--root',{quote(root)})\n"
            f"$LocalBin={quote(local_bin)}\n"
            "$publishGlobalBinstubs=$true\n"
            f"$DryRun={'$true' if dry_run else '$false'}\n"
            "$BinstubNames=@(" + ",".join(quote(name) for name in _COMMANDS) + ")\n"
            "function Write-Changed { param($message) }\n" + policy
        )
        argv = [shell, "-NoProfile", "-NonInteractive", "-Command", script]
    else:
        if os.name == "nt":
            git_bash = Path(os.environ.get("ProgramFiles", "")) / "Git" / "bin" / "bash.exe"
            if not git_bash.is_file():
                pytest.skip("Git Bash unavailable; do not use the WSL launcher")
            shell = str(git_bash)
        else:
            shell = shutil.which("bash")
            if shell is None:
                pytest.skip("Native Bash unavailable")
        branch = installer.split("  uninstall)\n", 1)[1]
        policies = branch.split('      if [[ "$PUBLISH_GLOBAL_BINSTUBS" == 1 ]]; then\n')[1:]
        policy = policies[0 if dry_run else 1].split("\n      fi", 1)[0]
        policy = policy.split("\n      else", 1)[0]
        script = (
            "set -e\n"
            "chg() { :; }\n"
            "if command -v cygpath >/dev/null; then\n"
            ' py="$(cygpath -u "$1")"; SCRIPT_DIR="$(cygpath -u "$2")"; '
            'LOCAL_BIN="$(cygpath -u "$4")"\n'
            'else py="$1"; SCRIPT_DIR="$2"; LOCAL_BIN="$4"; fi\n'
            'INSTALL_DIR="$3"\n' + policy
        )
        argv = [str(shell), "--noprofile", "--norc", "-c", script,
                "logger-policy", sys.executable, str(payload / "scripts"), str(root), str(local_bin)]
    result = subprocess.run(
        argv, cwd=root.parent, env=env, capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for name in foreign:
        assert (local_bin / name).read_bytes() == original[name], name
        assert str(local_bin / name) not in result.stdout
    for name in owned:
        if not dry_run and (native == "ps1") != (os.name == "nt"):
            assert (local_bin / name).read_bytes() == original[name]
            assert name not in result.stdout
        elif dry_run:
            assert (local_bin / name).read_bytes() == original[name]
            assert name in result.stdout
        else:
            assert not (local_bin / name).exists(), name
    assert (root / "deploy-manifest.json").read_bytes() == manifest
    assert (root / "config.yaml").read_bytes() == b"preserved configuration\n"
    assert (root / "session-state" / "sentinel").read_bytes() == b"preserved session data\n"
    assert (root / "cache" / "python" / "sentinel").read_bytes() == b"preserved cache\n"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux lifecycle interpreter custody")
def test_snapshot_fixture_supervisor_has_native_interpreter_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT", "fixture-context")
    env = _isolated_install_env(tmp_path / "home")
    interpreter = Path(env["COPILOT_EXTENSIONS_DAEMON_PYTHON"])
    assert interpreter.is_relative_to(tmp_path) and not interpreter.is_symlink()
    result = subprocess.run(
        ["bash", "-c", 'source "$1"; _di_lifecycle lease-fields 30 60',
         "bash", str(_PLUGIN_ROOT / "scripts/daemon_instances.sh")],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0 and result.stdout, result.stdout + result.stderr


def _stage_release_payload(tmp_path: Path) -> Path:
    publisher = _stage_payload(tmp_path)
    repository = _PLUGIN_ROOT.parents[1]
    roster_path = Path(".github") / "plugin" / "marketplace.json"
    roster = json.loads((repository / roster_path).read_text(encoding="utf-8"))
    roster["plugins"] = [
        entry for entry in roster["plugins"] if entry["name"] == "agent-logger"
    ]
    assert len(roster["plugins"]) == 1
    roster["plugins"][0]["source"] = "release/agent-logger"
    staged_roster = tmp_path / roster_path
    staged_roster.parent.mkdir(parents=True)
    staged_roster.write_text(json.dumps(roster), encoding="utf-8")
    payload = tmp_path / "release" / "agent-logger"
    shutil.copytree(publisher, payload)
    # A shipped snapshot must own its library graph, not retain DEV references
    # that escape to ../../libs after its original publisher disappears.
    previous_path = sys.path[:]
    try:
        materializer = runpy.run_path(str(repository / "tools" / "materialize_main.py"))
        log = materializer["materialize_uv_editable_ref_into"](
            source_consumer_dir=publisher,
            dest_consumer_dir=payload,
            canonical_root=tmp_path,
            dest_root=tmp_path,
        )
        log += materializer["mie"].materialize_ref_into(
            source_consumer_dir=publisher,
            dest_consumer_dir=payload,
            canonical_root=tmp_path,
            dest_root=tmp_path,
        )
    finally:
        sys.path[:] = previous_path
    assert not any(line.startswith("SKIP ") for line in log), log
    source_paths = re.findall(
        r'path\s*=\s*"([^"]+)"',
        (payload / "pyproject.toml").read_text(encoding="utf-8"),
    )
    assert source_paths
    for source in source_paths:
        library = (payload / source).resolve()
        assert library.is_relative_to(payload.resolve())
        assert (library / "pyproject.toml").is_file()
    return payload


@pytest.mark.guard
def test_release_payload_materializes_activation_closure(tmp_path: Path) -> None:
    payload = _stage_release_payload(tmp_path)
    lease = payload / "libs" / "single-instance-lease"
    assert (lease / "pyproject.toml").is_file()
    assert (lease / "src" / "single_instance_lease" / "operation.py").is_file()
    driver = payload / "libs" / "update-driver"
    assert (driver / "src/update_driver/first_use.py").is_file()
    assert (driver / "scripts/first-use.ps1").is_file()
    assert (driver / "scripts/first-use.sh").is_file()


@pytest.mark.guard
def test_offline_uv_installs_transitive_local_sources(tmp_path: Path) -> None:
    for lib in (
        "plugin-activation", "dropin-registry", "plugin-resolve", "single-instance-lease",
    ):
        shutil.copytree(
            _PLUGIN_ROOT.parents[1] / "libs" / lib,
            tmp_path / "libs" / lib,
            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "tests"),
        )
    env = _isolated_install_env(tmp_path / "home")
    _offline_uv(tmp_path, env)
    uv = shutil.which("uv", path=env["PATH"])
    assert uv is not None
    runtime = tmp_path / "runtime"
    venv.EnvBuilder(with_pip=False, symlinks=False).create(runtime)
    site = Path(sysconfig.get_path(
        "purelib", vars={"base": str(runtime), "platbase": str(runtime)},
    ))
    shutil.copytree(tmp_path / "offline-uv" / "PyYAML", site, dirs_exist_ok=True)
    python = (
        runtime / "Scripts" / "python.exe" if os.name == "nt" else runtime / "bin" / "python"
    )
    commands = [
        [
            uv, "pip", "install", "--python", str(python), "--reinstall", "--quiet",
            "--exclude-newer", "2000-01-01T00:00:00Z",
            str(tmp_path / "libs" / "plugin-activation"),
        ],
        [
            str(python), "-I", "-c",
            "import json, plugin_activation, single_instance_lease;"
            "print(json.dumps([plugin_activation.__file__,"
            "plugin_activation.preservation.__file__, single_instance_lease.__file__,"
            "single_instance_lease.operation.__file__]))",
        ],
    ]
    for command in commands:
        result = subprocess.run(
            command, env=env, capture_output=True, text=True, timeout=10,
            check=False,
            creationflags=_NO_WINDOW if os.name == "nt" else 0,
        )
        assert result.returncode == 0, result.stdout + result.stderr
    assert all(
        Path(module).is_relative_to(runtime) for module in json.loads(result.stdout)
    )


@pytest.mark.skipif(os.name == "nt", reason="POSIX installer behavior")
# Regression (coverage-guided-ci's full-matrix local validation pass,
# 2026-10-04): same class of gap -- two sequential timeout=30 subprocess
# calls mean a worst case near 60s, past the 30s blanket default.
@pytest.mark.timeout(90)
def test_stamp_replaces_dangling_legacy_binstub(tmp_path: Path) -> None:
    payload = _stage_payload(tmp_path)
    home = tmp_path / "home"
    env = _isolated_install_env(home)
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    binstub = local_bin / "agent-logger"
    binstub.symlink_to(home / ".agent-logger" / ".venv" / "bin" / "agent-logger")
    result = subprocess.run(
        ["bash", str(payload / "scripts" / "install.sh"), "stamp"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert binstub.is_file()
    assert not binstub.is_symlink()
    assert "agent-logger binstub -- self-provisioning" in binstub.read_text(
        encoding="utf-8"
    )
    assert "stamped-version: No such file or directory" not in result.stderr
    for command in _COMMANDS:
        command_path = local_bin / command
        assert command_path.is_file(), command
        assert os.access(command_path, os.X_OK), command
    auxiliary = (local_bin / "collate-session").read_text(encoding="utf-8")
    assert 'exec "$_shim" "$@"' in auxiliary
    assert "command -v collate-session" not in auxiliary
    payload_dir = Path(
        (home / ".agent-logger" / "payload-dir").read_text(encoding="utf-8").strip()
    )
    assert payload_dir.is_dir()
    assert payload_dir != _PLUGIN_ROOT
    assert (payload_dir / "bin" / "collate-session").is_file()
    shutil.rmtree(payload)
    shadow_bin = tmp_path / "shadow-bin"
    shadow_bin.mkdir()
    shadow = shadow_bin / "collate-session"
    shadow.write_text("#!/bin/sh\nexit 91\n", encoding="utf-8")
    shadow.chmod(0o755)
    env["AGENT_LOGGER_NO_SELFPROVISION"] = "1"
    env["PATH"] = f"{shadow_bin}{os.pathsep}{env.get('PATH', '')}"
    delegated = subprocess.run(
        [str(local_bin / "collate-session"), "--example-argument"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert delegated.returncode == 1, delegated.stdout + delegated.stderr
    assert "runtime not provisioned" in delegated.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows installer behavior")
# Regression (coverage-guided-ci's full-matrix local validation pass,
# 2026-10-04): same class of gap -- two sequential subprocess calls
# (timeout=90, timeout=30) mean a worst case near 120s, past the 30s
# blanket default.
@pytest.mark.timeout(150)
def test_windows_stamp_publishes_complete_command_family(tmp_path: Path) -> None:
    payload = _stage_payload(tmp_path)
    home = tmp_path / "home"
    env = _isolated_install_env(home)
    powershell = shutil.which("pwsh") or shutil.which("powershell")
    assert powershell is not None
    result = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(payload / "scripts" / "install.ps1"),
            "stamp",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=_STAMP_TIMEOUT_SECONDS,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    snapshot = Path((home / ".agent-logger/payload-dir").read_text().strip())
    assert (snapshot / "libs/zdd/pyproject.toml").is_file()
    local_bin = home / ".local" / "bin"
    for command in _COMMANDS:
        assert (local_bin / f"{command}.ps1").is_file(), command
        assert (local_bin / f"{command}.cmd").is_file(), command
    auxiliary = (local_bin / "collate-session.ps1").read_text(encoding="utf-8")
    assert "COPILOT_PLUGIN_ROOT" in auxiliary
    assert r"bin\$($_command).ps1" in auxiliary
    shutil.rmtree(payload)
    env["AGENT_LOGGER_NO_SELFPROVISION"] = "1"
    delegated = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(local_bin / "collate-session.ps1"),
            "--example-argument",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert delegated.returncode == 1, delegated.stdout + delegated.stderr
    assert "runtime not provisioned" in delegated.stderr


def test_installers_preserve_payload_delegating_auxiliary_wrappers() -> None:
    install_ps1 = _INSTALL_PS1.read_text(encoding="utf-8")
    install_sh = _INSTALL_SH.read_text(encoding="utf-8")

    assert "function Write-Binstubs" in install_ps1
    assert "Deploy-AuxiliaryCompatibilityBinstubs" in install_ps1.split(
        "function Write-Binstubs", 1
    )[1].split("function Install-Package", 1)[0]
    install_package = install_sh.split("install_package() {", 1)[1].split(
        "write_units() {", 1
    )[0]
    assert "deploy_auxiliary_compatibility_binstubs" in install_package
    assert 'ln -sf "${LINK_DIR}/bin/${name}"' not in install_package
    assert "publish_payload_snapshot" in install_package
    assert "Publish-PayloadSnapshot | Out-Null" in install_ps1.split(
        "function Install-Package", 1
    )[1].split("function Register-SyncTask", 1)[0]


def test_windows_update_rebinds_existing_sync_task_runtime() -> None:
    install_ps1 = _INSTALL_PS1.read_text(encoding="utf-8")
    update_binding = install_ps1.split(
        "function Update-SyncTaskBinding", 1
    )[1].split("function Deploy-SelfProvisioningBinstub", 1)[0]
    update_action = install_ps1.split("'update' {", 1)[1].split(
        "'uninstall' {", 1
    )[0]

    assert "Set-ScheduledTask" in update_binding
    assert "$action = New-SyncTaskAction" in update_binding
    assert "-Action $action" in update_binding
    assert "no provisioned runtime" in update_binding
    # Action-only Set-ScheduledTask rebinding must never rewrite triggers;
    # principal migration preserves the incumbent task's existing triggers.
    set_line = next(line for line in update_binding.splitlines() if "Set-ScheduledTask" in line)
    assert "-Trigger" not in set_line
    assert "-Trigger $existingTask.Triggers" in update_binding
    assert "Sync-LoggerScheduledTask -LifecycleAction update" in update_action
    policy = (_INSTALL_PS1.parent / "windows-scheduled-task.ps1").read_text(encoding="utf-8")
    assert "$task -and $LifecycleAction -eq 'update'" in policy
    assert "Update-SyncTaskBinding" in policy


def test_windows_sync_task_writes_wrap_both_register_and_update_branches() -> None:
    """Both Register-SyncTask branches (existing-task update AND new-task
    creation), not just Update-SyncTaskBinding, must downgrade an Access
    Denied failure to a warning instead of aborting the install (a stale
    admin-only task ACL can just as easily block *creation* on a machine that
    has no task yet, e.g. after `schtasks /Delete`)."""
    install_ps1 = _INSTALL_PS1.read_text(encoding="utf-8")
    register_sync_task = install_ps1.split(
        "function Register-SyncTask", 1
    )[1].split("function Test-IsAccessDenied", 1)[0]

    assert register_sync_task.count("try {") == 2
    assert register_sync_task.count("Write-TaskAccessDeniedWarning") == 2
    assert "Write-TaskAccessDeniedWarning $_ 'update'" in register_sync_task
    assert "Write-TaskAccessDeniedWarning $_ 'register'" in register_sync_task


def _extract_ps1_functions(*names: str) -> str:
    install_ps1 = _INSTALL_PS1.read_text(encoding="utf-8")
    chunks = []
    for name in names:
        rest = install_ps1.split(f"function {name}", 1)[1]
        # Each of these functions is closed by a `}` at column 0 (the file's
        # top-level function-closing convention).
        body = rest.split("\n}\n", 1)[0]
        chunks.append(f"function {name}{body}\n}}")
    return "\n\n".join(chunks)


@pytest.mark.parametrize("state", ["current", "noncurrent", "publication-retry", "unhealthy"])
@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_windows_legacy_completed_slot_reconciles_publication_without_rebuild(
    tmp_path: Path, state: str, shell: str,
) -> None:
    host = shutil.which(shell)
    if host is None:
        pytest.skip("native PowerShell unavailable")
    script = tmp_path / "retained-publication.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        + _extract_ps1_functions("Install-Package")
        + r"""
$InstallDir = $env:FIXTURE_ROOT
$LocalBin = Join-Path $InstallDir 'local-bin'
$SrcVersion = '1.2.3'
$script:SourceRuntimeIdentity = $null
$script:RuntimeConstructionReuse = $true
$script:publishGlobalBinstubs = $false
$current = Join-Path $InstallDir 'current-version'
$manifest = Join-Path $InstallDir 'deploy-manifest.json'
$slot = Join-Path $InstallDir 'versions\1.2.3'
New-Item -ItemType Directory -Path $slot -Force | Out-Null
$completion = Join-Path $slot '.install-complete.json'
[IO.File]::WriteAllText($completion, '{"version":"1.2.3","retained":true}')
$before = [IO.File]::ReadAllBytes($completion)
[IO.File]::WriteAllText($current, $(if ($env:FIXTURE_STATE -eq 'current') {'1.2.3'} else {'1.2.2'}))
[IO.File]::WriteAllText($manifest, '{"source":{"version":"1.2.2"}}')
$script:published = 0
function Assert-SourceRuntime {}
function Ensure-UvIndex {}
function Ensure-Uv { return 'unused-offline-uv' }
function Invoke-VersionedSlotClean { $script:RuntimeConstructionReuse = $true }
function Test-LoggerRuntimeHealthy { return $env:FIXTURE_STATE -ne 'unhealthy' }
function Invoke-VersionedActivate {
    if (-not (Test-LoggerRuntimeHealthy)) { return $false }
    [IO.File]::WriteAllText($current, $SrcVersion)
    return $true
}
function Deploy-ResolverHelpers {}
function Publish-PayloadSnapshot {}
function Write-SyncTaskLauncher {}
function New-SignedVenv { throw 'Completed immutable slot must not be rebuilt' }
function Write-LoggerDeployManifest {
    $script:published++
    if ($env:FIXTURE_STATE -eq 'publication-retry' -and $script:published -eq 1) {
        throw 'synthetic publication refusal after activation'
    }
    [IO.File]::WriteAllText($manifest, '{"source":{"version":"1.2.3"}}')
}
if ($env:FIXTURE_STATE -eq 'unhealthy') {
    try { Install-Package; throw 'Unhealthy reuse incorrectly succeeded' }
    catch {
        if ($_.Exception.Message -eq 'Unhealthy reuse incorrectly succeeded') { throw }
    }
    if ($script:published -ne 0) { throw 'Unhealthy slot published a receipt' }
} else {
    if ($env:FIXTURE_STATE -eq 'publication-retry') {
        try { Install-Package; throw 'Expected initial publication refusal' }
        catch {
            if ($_.Exception.Message -ne 'synthetic publication refusal after activation') { throw }
        }
    }
    Install-Package
    if ([IO.File]::ReadAllText($current) -ne $SrcVersion) { throw 'Retained target not selected' }
    $receipt = Get-Content -Raw $manifest | ConvertFrom-Json
    if ($receipt.source.version -ne $SrcVersion) { throw 'Successful reuse retained the stale receipt' }
}
if ([Convert]::ToBase64String($before) -ne [Convert]::ToBase64String([IO.File]::ReadAllBytes($completion))) {
    throw 'Completed slot changed'
}
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [host, "-NoProfile", "-NonInteractive", "-File", str(script)],
        env={**os.environ, "FIXTURE_ROOT": str(tmp_path), "FIXTURE_STATE": state},
        text=True, capture_output=True, timeout=30,
        creationflags=_NO_WINDOW if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("state", ["current", "noncurrent", "publication-retry", "unhealthy"])
def test_posix_legacy_completed_slot_reconciles_publication_without_rebuild(
    tmp_path: Path, state: str,
) -> None:
    host: Path | None
    if os.name == "nt":
        git = shutil.which("git")
        host = Path(git).resolve().parents[1] / "bin" / "bash.exe" if git else None
        if host is None or not host.is_file():
            pytest.skip("Git Bash unavailable")
    else:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("Bash unavailable")
        host = Path(bash)
    body = _INSTALL_SH.read_text(encoding="utf-8").split("install_package() {", 1)[1]
    body = body.split("\n}\n", 1)[0]
    script = tmp_path / "retained-publication.sh"
    script.write_text(
        "set -eu\ninstall_package() {" + body + "\n}\n" + r"""
INSTALL_DIR="$PWD/runtime"
LOCAL_BIN="$PWD/local-bin"
SRC_VERSION=1.2.3
SOURCE_RUNTIME_IDENTITY=''
PUBLISH_GLOBAL_BINSTUBS=0
_RUNTIME_CONSTRUCTION_REUSE=1
mkdir -p "$INSTALL_DIR/versions/$SRC_VERSION"
printf 'retained\n' > "$INSTALL_DIR/versions/$SRC_VERSION/.install-complete.json"
if [[ "$FIXTURE_STATE" == current ]]; then selected="$SRC_VERSION"; else selected=1.2.2; fi
printf '%s' "$selected" > "$INSTALL_DIR/current-version"
printf 'stale' > "$INSTALL_DIR/receipt"
published=0
_assert_source_runtime() { return 0; }
_ensure_uv_index() { return 0; }
ensure_uv() { printf 'unused-offline-uv'; }
_versioned_slot_clean() { _RUNTIME_CONSTRUCTION_REUSE=1; }
_test_runtime_healthy() { [[ "$FIXTURE_STATE" != unhealthy ]]; }
_versioned_activate() {
    _test_runtime_healthy || return 1
    printf '%s' "$SRC_VERSION" > "$INSTALL_DIR/current-version"
}
deploy_runtime_helpers() { return 0; }
_fail() { printf '%s\n' "$*" >&2; }
publish_payload_snapshot() {
    published=$((published + 1))
    if [[ "$FIXTURE_STATE" == publication-retry && "$published" == 1 ]]; then return 1; fi
    printf '%s' "$SRC_VERSION" > "$INSTALL_DIR/receipt"
}
if [[ "$FIXTURE_STATE" == unhealthy ]]; then
    if install_package; then exit 20; fi
    [[ "$published" == 0 ]]
else
    if [[ "$FIXTURE_STATE" == publication-retry ]]; then
        if install_package; then exit 21; fi
    fi
    install_package
    [[ "$(cat "$INSTALL_DIR/current-version")" == "$SRC_VERSION" ]]
    [[ "$(cat "$INSTALL_DIR/receipt")" == "$SRC_VERSION" ]]
fi
[[ "$(cat "$INSTALL_DIR/versions/$SRC_VERSION/.install-complete.json")" == retained ]]
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [str(host), "--noprofile", "--norc", script.name], cwd=tmp_path,
        env={**os.environ, "FIXTURE_STATE": state},
        text=True, capture_output=True, timeout=30,
        creationflags=_NO_WINDOW if os.name == "nt" else 0,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows installer entrypoint")
@pytest.mark.timeout(300)
def test_windows_legacy_provision_retry_repairs_receipt_after_activation(tmp_path: Path) -> None:
    payload = _stage_release_payload(tmp_path)
    home = tmp_path / "home"
    env = _isolated_install_env(home)
    _offline_uv(tmp_path, env)
    binding = payload / "scripts" / "command_binding.py"
    text = binding.read_text(encoding="utf-8")
    text = text.replace(
        'if __name__ == "__main__":',
        'if __name__ == "__main__":\n'
        '    if os.environ.get("FIXTURE_REFUSE_MANIFEST") == "1" and "--write-manifest" in sys.argv:\n'
        '        raise SystemExit("fixture publication refusal after activation")',
    )
    binding.write_text(text, encoding="utf-8")
    host = shutil.which("pwsh") or shutil.which("powershell")
    assert host is not None
    command = [
        host, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
        "-File", str(payload / "scripts" / "install.ps1"), "provision",
    ]
    options: dict[str, Any] = dict(
        capture_output=True, text=True, timeout=120,
        creationflags=_NO_WINDOW,
    )
    first = subprocess.run(command, env={**env, "FIXTURE_REFUSE_MANIFEST": "1"}, **options)
    assert first.returncode != 0
    assert "fixture publication refusal after activation" in first.stdout + first.stderr
    _assert_complete_runtime(home)
    root = home / ".agent-logger"
    version = (root / "current-version").read_text().strip()
    completion = root / "versions" / version / ".install-complete.json"
    before = (completion.stat().st_mtime_ns, completion.read_bytes())
    retried = subprocess.run(command, env=env, **options)
    assert retried.returncode == 0, retried.stdout + retried.stderr
    assert (completion.stat().st_mtime_ns, completion.read_bytes()) == before
    assert (root / "current-version").read_text().strip() == version
    manifest = json.loads((root / "deploy-manifest.json").read_text())
    assert manifest["source"]["version"] == version


@pytest.mark.guard
@pytest.mark.parametrize("shell", ["powershell.exe", "pwsh"])
def test_windows_task_access_denied_classifier_downgrades_and_rethrows(
    tmp_path: Path, shell: str
) -> None:
    """Regression for both catch outcomes of the stale-ACL handling: an
    Access Denied error is downgraded to a warning (install continues), while
    any other exception still propagates (install still fails loudly). Runs
    under both Windows PowerShell 5.1 (`powershell.exe`) and PowerShell 7
    (`pwsh`) since the installer must work on either."""
    exe = shutil.which(shell)
    if not exe:
        pytest.skip(f"{shell} is not installed")
    env = _isolated_install_env(tmp_path / "home")
    env.update(
        POWERSHELL_TELEMETRY_OPTOUT="1",
        POWERSHELL_UPDATECHECK="Off",
    )
    harness = tmp_path / f"harness-{shell.replace('.exe', '')}.ps1"
    harness.write_text(
        "[Console]::Error.WriteLine('CLASSIFIER-HARNESS-STARTED')\n"
        + _extract_ps1_functions("Test-IsAccessDenied", "Write-TaskAccessDeniedWarning")
        + """

function Write-Warn2 { param([string]$m) Write-Host "WARN: $m" }
$TaskName = 'Test Task'

$deniedRecord = $null
try { throw [System.UnauthorizedAccessException]::new('Access is denied.') }
catch { $deniedRecord = $_ }

$otherRecord = $null
try { throw [System.IO.IOException]::new('disk full') }
catch { $otherRecord = $_ }

Write-TaskAccessDeniedWarning $deniedRecord 'update'
Write-Host 'DENIED-HANDLED-WITHOUT-THROW'

try {
    Write-TaskAccessDeniedWarning $otherRecord 'update'
    Write-Host 'SHOULD-NOT-REACH-HERE'
} catch {
    Write-Host "OTHER-RETHROWN: $($_.Exception.Message)"
}
""",
        encoding="utf-8",
    )
    result = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-File", str(harness)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=_HARNESS_TIMEOUT_SECONDS,
        creationflags=_NO_WINDOW if os.name == "nt" else 0,
    )
    assert result.stderr == "CLASSIFIER-HARNESS-STARTED\n"
    assert "WARN: could not update scheduled task 'Test Task' (Access is denied)" in result.stdout
    assert "DENIED-HANDLED-WITHOUT-THROW" in result.stdout
    assert "OTHER-RETHROWN: disk full" in result.stdout
    assert "SHOULD-NOT-REACH-HERE" not in result.stdout


def test_installers_scope_sync_supervision_by_install_root() -> None:
    install_ps1 = _INSTALL_PS1.read_text(encoding="utf-8")
    install_sh = _INSTALL_SH.read_text(encoding="utf-8")
    launcher = _LOGGER_SYNC_PS1.read_text(encoding="utf-8")

    assert 'TIMER_NAME="agent-logger-sync${SERVICE_SUFFIX:+-$SERVICE_SUFFIX}"' in install_sh
    assert "Environment=AGENT_LOGGER_HOME=${INSTALL_DIR}" in install_sh
    assert "Agent Logger Session Sync - $serviceSuffix" in install_ps1
    # Windows publishes scripts/logger-sync.ps1 as <InstallDir>\bin\session-sync-task.ps1;
    # the published launcher scopes AGENT_LOGGER_HOME to the parent of its own bin.
    assert "$TaskLauncher = Join-Path (Join-Path $InstallDir 'bin') 'session-sync-task.ps1'" in install_ps1
    publisher = install_ps1.split("function Write-SyncTaskLauncher {", 1)[1]
    assert "$source = Join-Path $ScriptDir 'logger-sync.ps1'" in publisher
    assert "Publish-SyncTaskFile -Content $launcherContent -Destination $TaskLauncher" in publisher
    assert "$_root = Split-Path -Parent $PSScriptRoot" in launcher
    assert "$env:AGENT_LOGGER_HOME = $_root" in launcher
    assert "AGENT_LOGGER_HOME" not in launcher.replace("$env:AGENT_LOGGER_HOME = $_root", "", 1)


def test_posix_snapshot_uses_self_staged_payload_not_original() -> None:
    install_sh = _INSTALL_SH.read_text(encoding="utf-8")
    publisher = install_sh.split("publish_payload_snapshot() {", 1)[1].split(
        "# Cheap 'stamp'", 1
    )[0]

    assert 'cp -a "${PLUGIN_DIR}/."' in publisher
    assert "COPILOT_PLUGIN_STAGED_FROM" not in publisher


# Keep the existing per-test ceiling above the native provisioning subprocess.
@pytest.mark.timeout(450)
def test_provision_publishes_durable_compatibility_wrappers(
    tmp_path: Path,
) -> None:
    payload = _stage_release_payload(tmp_path)
    home = tmp_path / "home"
    env = _isolated_install_env(home)
    calls = _offline_uv(tmp_path, env)
    if os.name == "nt":
        powershell = shutil.which("pwsh") or shutil.which("powershell")
        assert powershell is not None
        command = [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(payload / "scripts" / "install.ps1"),
            "provision",
        ]
        wrapper = home / ".local" / "bin" / "collate-session.ps1"
    else:
        command = ["bash", str(payload / "scripts" / "install.sh"), "provision"]
        wrapper = home / ".local" / "bin" / "collate-session"

    provision = subprocess.run(
        command,
        env=env,
        cwd=payload,
        capture_output=True,
        text=True,
        timeout=420,
        check=False,
    )
    assert provision.returncode == 0, provision.stdout + provision.stderr
    snapshot = Path(
        (home / ".agent-logger" / "payload-dir").read_text(encoding="utf-8").strip()
    )
    assert snapshot.is_dir()
    assert wrapper.is_file()
    assert calls.is_file()
    installs = [json.loads(line) for line in calls.read_text().splitlines()]
    bootstrap = [args for args in installs if "setuptools>=83.0.0" in args]
    assert len(bootstrap) == 1 and "pyyaml>=6.0" in bootstrap[0]
    closure = [
        args for args in installs
        if "--reinstall-package" in args and "agent-logger" in args
    ]
    assert len(closure) == 1
    _assert_complete_runtime(home)
    manifest = json.loads((home / ".agent-logger" / "deploy-manifest.json").read_text(encoding="utf-8-sig"))
    assert manifest["commandLifecycle"]["owner"]["pluginId"] == "agent-logger"


# Regression (coverage-guided-ci's full-matrix local validation pass,
# 2026-10-04): same class as `test_provision_publishes_durable_compatibility_
# wrappers` above -- two sequential subprocess.run calls (timeout=90,
# timeout=420) mean a worst case near 510s on Windows (480s on POSIX).
# Materialization, offline tools and source removal precede provisioning too;
# retain 120 seconds of setup headroom above both native child deadlines.
@pytest.mark.timeout(630 if os.name == "nt" else 600)
def test_stamp_supports_first_use_provision_from_snapshot_only(tmp_path: Path) -> None:
    started = time.monotonic()

    def completed(phase: str) -> None:
        print(f"snapshot fixture: {phase}; elapsed={time.monotonic() - started:.2f}s", flush=True)

    payload = _stage_release_payload(tmp_path)
    completed("release payload materialized")
    home = tmp_path / "home"
    version = next(
        line.split('"')[1]
        for line in (_PLUGIN_ROOT / "pyproject.toml").read_text(encoding="utf-8").splitlines()
        if line.startswith("version = ")
    )
    env = _isolated_install_env(home)
    calls = _offline_uv(tmp_path, env)
    completed("offline tools prepared")

    if os.name == "nt":
        powershell = shutil.which("pwsh") or shutil.which("powershell")
        assert powershell is not None
        stamp = [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(payload / "scripts" / "install.ps1"),
            "stamp",
        ]
        wrapper = home / ".local" / "bin" / "agent-logger.ps1"
        invoke = [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(wrapper),
            "version",
        ]
    else:
        stamp = ["bash", str(payload / "scripts" / "install.sh"), "stamp"]
        wrapper = home / ".local" / "bin" / "agent-logger"
        invoke = [str(wrapper), "version"]

    stamp_output = tmp_path / "stamp.stdout"
    stamp_errors = tmp_path / "stamp.stderr"
    stamp_timeout = None
    with stamp_output.open("w", encoding="utf-8") as stdout, stamp_errors.open(
        "w", encoding="utf-8",
    ) as stderr:
        try:
            stamped = subprocess.run(
                stamp, env=env, stdout=stdout, stderr=stderr,
                timeout=_STAMP_TIMEOUT_SECONDS, check=False,
            )
        except subprocess.TimeoutExpired as error:
            stamped = None
            stamp_timeout = str(error)
    if stamped is None or stamped.returncode != 0:
        pytest.fail(
            f"{stamp_timeout or ''}\n"
            f"{stamp_output.read_text(encoding='utf-8', errors='replace')}"
            f"{stamp_errors.read_text(encoding='utf-8', errors='replace')}"
        )
    assert not calls.exists(), "stamp must defer dependency installation"
    assert not (home / ".agent-logger" / ".venv").exists()
    completed("native stamp completed")

    snapshot = Path(
        (home / ".agent-logger" / "payload-dir").read_text(encoding="utf-8").strip()
    )
    assert (snapshot / "scripts" / "installer-engine.sh").is_file()
    assert (snapshot / "scripts" / "installer-engine.ps1").is_file()
    assert (snapshot / "snapshot-provenance.json").is_file()
    for component in (
        "versioned_runtime.py",
        "versioned_runtime_leases.py",
        "versioned_runtime_construction.py",
        "versioned_runtime_source.py",
        "versioned_runtime_publication.py",
        "installer_dependency_policy.py",
        "installer_dependency_config.py", "installer_retained_content.py",
    ):
        assert (snapshot / "scripts" / component).is_file(), component
    assert '. "$SCRIPT_DIR/installer-engine.sh"' in (
        snapshot / "scripts" / "install.sh"
    ).read_text(encoding="utf-8")
    assert ". (Join-Path $PSScriptRoot 'installer-engine.ps1')" in (
        snapshot / "scripts" / "install.ps1"
    ).read_text(encoding="utf-8")

    shutil.rmtree(payload)
    shutil.rmtree(tmp_path / "plugins")
    shutil.rmtree(tmp_path / "libs")
    completed("original source removed")

    output = tmp_path / "first-use.stdout"
    errors = tmp_path / "first-use.stderr"
    timeout_error = None
    with output.open("w", encoding="utf-8") as stdout, errors.open("w", encoding="utf-8") as stderr:
        try:
            provision = subprocess.run(
                invoke,
                env=env,
                cwd=snapshot,
                stdout=stdout,
                stderr=stderr,
                timeout=420,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            provision = None
            timeout_error = str(error)
    observed_output = output.read_text(encoding="utf-8", errors="replace")
    observed_errors = errors.read_text(encoding="utf-8", errors="replace")
    if provision is None or provision.returncode != 0:
        driver = home / ".copilot-extensions" / "update-driver"
        diagnostics = "\n".join(
            f"{path.name}:\n{path.read_text(errors='replace')[-16000:]}"
            for path in driver.rglob("*.log") if path.is_file()
        )
        pytest.fail(f"{timeout_error or ''}\n{observed_output}{observed_errors}{diagnostics}")
    assert f"agent-logger {version}" in observed_output
    assert calls.is_file()
    assert any(json.loads(line)[:1] == ["build"] for line in calls.read_text().splitlines())
    _assert_complete_runtime(home)
    manifest = json.loads((home / ".agent-logger" / "deploy-manifest.json").read_text(encoding="utf-8-sig"))
    assert manifest["commandLifecycle"]["owner"]["pluginId"] == "agent-logger"


# Regression (coverage-guided-ci's full-matrix local validation pass,
# 2026-10-04): same class of gap -- two sequential timeout=60 subprocess
# calls mean a worst case near 120s, past the 30s blanket default.
@pytest.mark.timeout(150)
def test_stamp_reuses_pre_adoption_same_version_snapshot(tmp_path: Path) -> None:
    payload = _stage_payload(tmp_path)
    home = tmp_path / "home"
    version = next(
        line.split('"')[1]
        for line in (_PLUGIN_ROOT / "pyproject.toml").read_text(encoding="utf-8").splitlines()
        if line.startswith("version = ")
    )
    legacy_snapshot = home / ".agent-logger" / "snapshots" / version
    shutil.copytree(payload, legacy_snapshot)
    legacy_bin = legacy_snapshot / "bin" / "agent-logger"
    legacy_bin.parent.mkdir(parents=True, exist_ok=True)
    legacy_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    legacy_bin.chmod(0o755)
    install_sh = legacy_snapshot / "scripts" / "install.sh"
    install_ps1 = legacy_snapshot / "scripts" / "install.ps1"
    install_sh.write_text("#!/usr/bin/env bash\n# legacy self-contained install\n", encoding="utf-8")
    install_ps1.write_text("<# legacy self-contained install #>\n", encoding="utf-8")

    env = _isolated_install_env(home)
    if os.name == "nt":
        powershell = shutil.which("pwsh") or shutil.which("powershell")
        assert powershell is not None
        command = [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(payload / "scripts" / "install.ps1"),
            "stamp",
        ]
    else:
        command = ["bash", str(payload / "scripts" / "install.sh"), "stamp"]

    result = subprocess.run(
        command,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "incomplete" not in result.stderr.lower()

    snapshot = Path(
        (home / ".agent-logger" / "payload-dir").read_text(encoding="utf-8").strip()
    )
    assert snapshot == legacy_snapshot

    sentinel = snapshot / ".snapshot-sentinel"
    sentinel.write_text("keep", encoding="utf-8")
    repeat = subprocess.run(
        command,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert repeat.returncode == 0, repeat.stderr
    assert sentinel.read_text(encoding="utf-8") == "keep"


@pytest.mark.timeout(120)
@pytest.mark.parametrize("case", ["healthy-cell-global-cold", "cold-custom-global-healthy"])
def test_auxiliary_pre_contract_dispatch_uses_effective_runtime(tmp_path: Path, case: str) -> None:
    helpers = runpy.run_path(str(_PLUGIN_ROOT / "tests/test_runtime_gate.py"))
    payload = _stage_payload(tmp_path)
    home = tmp_path / "home"
    env = _isolated_install_env(home)
    suffix = "ps1" if os.name == "nt" else "sh"
    if os.name == "nt":
        shell = shutil.which("powershell.exe")
        assert shell is not None
        prefix = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
        stamp = prefix + [str(payload / "scripts/install.ps1"), "stamp"]
    else:
        prefix = ["bash"]
        stamp = prefix + [str(payload / "scripts/install.sh"), "stamp"]
    kwargs: dict[str, Any] = dict(
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60,
        creationflags=_NO_WINDOW if os.name == "nt" else 0,
    )
    result = subprocess.run(stamp, **{**kwargs, "timeout": _STAMP_TIMEOUT_SECONDS})
    assert result.returncode == 0, result.stdout + result.stderr
    installation = home / ".agent-logger"
    snapshot = Path((installation / "payload-dir").read_text(encoding="utf-8-sig").strip())
    # Exact dispatcher blobs from 62fa19a4b5, including the old foreground installer.
    old_gate = (_PLUGIN_ROOT / "tests/fixtures" /
                f"pre-command-driver-runtime-gate.{suffix}.txt").read_text(encoding="utf-8").encode("utf-8")
    assert hashlib.sha256(old_gate).hexdigest() == {
        "ps1": "b8dc70821b7982e6a20df9df483429cddfa4b1a01c189a2e2e4ca40423208fa8",
        "sh": "2ea2af737ce935b18f8e7ae70a7c7ec1910b4f75cab19564fcddc2884a5167bd",
    }[suffix]
    (snapshot / "scripts" / f"runtime-gate.{suffix}").write_bytes(old_gate)
    resolver = snapshot / "scripts" / f"resolve-runtime.{suffix}"
    resolver_bytes = resolver.read_bytes()
    helpers["_write_gate_stubs"](snapshot)
    resolver.write_bytes(resolver_bytes)
    capture = tmp_path / "capture.json"
    env["TEST_CAPTURE"] = str(capture)
    if case == "healthy-cell-global-cold":
        effective = home / "marketplaces/example/plugins/agent-logger"
        context = effective / "install.json"
        effective.mkdir(parents=True)
        context.write_text("{}\n", encoding="utf-8")
        helpers["_fake_runtime"](effective)
        env.update({
            "TEST_CELL_ROOT": str(effective),
            "COPILOT_EXTENSIONS_CONTEXT": str(context),
            "TEST_INSTALLATION_STATUS": json.dumps({
                "status": "ready", "reason": "namespaced-active",
                "actualMode": "namespaced", "desiredMode": "namespaced",
                "installGeneration": 1, "context": str(context),
                "marketplaceId": "example--1234",
                "policy": {"state": "valid", "enabled": True},
            }),
        })
    else:
        helpers["_fake_runtime"](installation)
        effective = home / "custom-logger"
        env["AGENT_LOGGER_HOME"] = str(effective)
    ready_root = effective if case == "healthy-cell-global-cold" else installation
    completion = ready_root / "versions/9.9.9/.install-complete.json"
    completion.write_bytes(completion.read_text(encoding="utf-8").strip().encode("utf-8"))
    for name in _COMMANDS[1:]:
        command = home / ".local/bin" / (f"{name}.ps1" if os.name == "nt" else name)
        result = subprocess.run(prefix + [str(command), "--probe"], **kwargs)
        if case == "healthy-cell-global-cold":
            assert result.returncode == 0, result.stdout + result.stderr
            observed = json.loads(capture.read_text(encoding="utf-8"))
            assert observed["home"] == str(effective)
            assert observed["context"] == str(context)
            assert observed["installation_id"] == "example--1234/agent-logger"
            assert observed["args"] == ["--probe"]
            capture.unlink()
            assert not (installation / "versions").exists()
        else:
            assert result.returncode != 0, result.stdout + result.stderr
            assert "AGENT_LOGGER_NO_SELFPROVISION set" in result.stderr
            assert not effective.exists() and not capture.exists()
    assert not (home / ".copilot-extensions/update-driver").exists()
    assert not list(home.rglob(".provision*"))


# Regression (coverage-guided-ci's full-matrix local validation pass,
# 2026-10-04): same class of gap -- a single timeout=60 subprocess call,
# past the 30s blanket default.
@pytest.mark.timeout(90)
def test_scoped_stamp_avoids_global_compatibility_wrappers(tmp_path: Path) -> None:
    payload = _stage_payload(tmp_path)
    home = tmp_path / "home"
    install_dir = (
        home
        / ".copilot-extensions"
        / "marketplaces"
        / "example--1234"
        / "plugins"
        / "agent-logger"
    )
    env = _isolated_install_env(home)
    if os.name == "nt":
        powershell = shutil.which("pwsh") or shutil.which("powershell")
        assert powershell is not None
        command = [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(payload / "scripts" / "install.ps1"),
            "stamp",
            "-InstallDir",
            str(install_dir),
        ]
    else:
        command = [
            "bash",
            str(payload / "scripts" / "install.sh"),
            "stamp",
            "--install-dir",
            str(install_dir),
        ]
    result = subprocess.run(
        command,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (install_dir / "payload-dir").is_file()
    local_bin = home / ".local" / "bin"
    for command_name in _COMMANDS:
        assert not (local_bin / command_name).exists()
        assert not (local_bin / f"{command_name}.ps1").exists()
        assert not (local_bin / f"{command_name}.cmd").exists()


# --------------------------------------------------------------------------- #
# vendored-lib install-step regression                                        #
# --------------------------------------------------------------------------- #
#
# A dependency declared only in pyproject.toml is NOT enough for either
# installer: each vendored lib needs an explicit, source-attributable install
# before the main package's seasoned dependency resolution. A bare dependency
# name without its declared local mapping must not resolve from an unaged cache.
# This was missed for three new libs
# when schema v3's registered-project trust gate was added (confirmed live:
# a fresh install produced a package that raised `ModuleNotFoundError: No
# module named 'plugin_activation'` on every CLI invocation). These tests
# derive the expected lib set straight from pyproject.toml's own
# ``[tool.uv.sources]`` (the source of truth for "which packages are vendored
# path dependencies") rather than a hand-maintained list, so a future
# dependency add/rename that isn't matched by an install step fails here
# automatically -- no one has to remember to update a second, parallel list.

_PYPROJECT_TEXT = (_PLUGIN_ROOT / "pyproject.toml").read_text(encoding="utf-8")


def _vendored_path_dependencies() -> dict[str, str]:
    """Map each ``[tool.uv.sources]`` path-pinned package name to its vendored
    ``libs/<dir>`` directory name (e.g. ``"agent-plugin-activation" ->
    "plugin-activation"``). Matches both the real-copy form
    (``path = "libs/<dir>"``) and the `uv`-editable canonical-reference form
    (``path = "../../libs/<dir>", editable = true`` --
    vendor-pointer-generalization effort, Phase 1) -- a lib converted to the
    latter still needs its own explicit root in the install batch, exactly
    like a real copy does."""
    sources_match = re.search(
        r"\[tool\.uv\.sources\](.*?)(?:\n\[|\Z)", _PYPROJECT_TEXT, re.DOTALL
    )
    assert sources_match, "pyproject.toml has no [tool.uv.sources] table"
    mapping = {}
    for name, lib_dir in re.findall(
        r'^([\w-]+)\s*=\s*\{\s*path\s*=\s*"(?:\.\./)*libs/([\w-]+)"',
        sources_match.group(1),
        re.MULTILINE,
    ):
        mapping[name] = lib_dir
    assert mapping, "no path-pinned dependencies found in [tool.uv.sources]"
    return mapping


_VENDORED_LIB_DIRS = sorted(_vendored_path_dependencies().values())


def _install_sh_lib_positions() -> dict[str, int]:
    text = _INSTALL_SH.read_text(encoding="utf-8")
    main_marker = text.index(
        'invoke_uv_pip_install_resilient "${UV_CMD}" "${install_args[@]}"'
    )
    body = text[:main_marker]
    positions = {}
    for lib in _VENDORED_LIB_DIRS:
        package = next(name for name, directory in _vendored_path_dependencies().items() if directory == lib)
        index = body.find(f"{lib}:{package}")
        assert index != -1, f"install.sh has no batch root for libs/{lib}"
        positions[lib] = index
    return positions


def _install_ps1_lib_positions() -> dict[str, int]:
    text = _INSTALL_PS1.read_text(encoding="utf-8")
    main_marker = text.index("-PayloadDirToScrub $PluginDir -Arguments $installArgs")
    body = text[:main_marker]
    positions = {}
    for lib in _VENDORED_LIB_DIRS:
        index = body.find(f"Dir = '{lib}'")
        assert index != -1, f"install.ps1 has no install step for lib dir '{lib}'"
        positions[lib] = index
    return positions


@pytest.mark.parametrize(
    "positions_fn", [_install_sh_lib_positions, _install_ps1_lib_positions]
)
def test_installers_include_every_pyproject_vendored_lib_in_main_batch(
    positions_fn: Callable[[], dict[str, int]],
) -> None:
    """Canonical and materialized helpers remain explicit batch roots."""
    positions_fn()


@pytest.mark.parametrize(
    "positions_fn", [_install_sh_lib_positions, _install_ps1_lib_positions]
)
def test_installers_enumerate_plugin_activation_transitive_deps(
    positions_fn: Callable[[], dict[str, int]],
) -> None:
    """The batch retains the complete helper closure for UV to resolve."""
    positions = positions_fn()
    assert positions["plugin-activation"] > positions["dropin-registry"]
    assert positions["plugin-activation"] > positions["plugin-resolve"]


@pytest.mark.parametrize(
    "positions_fn", [_install_sh_lib_positions, _install_ps1_lib_positions]
)
def test_installers_install_driver_after_its_own_transitive_deps(
    positions_fn: Callable[[], dict[str, int]],
) -> None:
    positions = positions_fn()
    assert positions["update-driver"] > positions["agent-procutil"]
    assert positions["update-driver"] > positions["single-instance-lease"]


def test_install_ps1_falls_back_to_monorepo_libs_dir() -> None:
    """Unlike a plugin-local vendored copy (always present in a deployed
    payload), a local monorepo dev checkout may stage the plugin without its
    own libs\\ copy -- install.ps1 must resolve each lib against the
    top-level libs\\ directory in that case, mirroring install.sh's own
    ${PLUGIN_DIR}/../../libs/<lib> fallback."""
    text = _INSTALL_PS1.read_text(encoding="utf-8")
    assert r"..\..\libs\$($lib.Dir)" in text
