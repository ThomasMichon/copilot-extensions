from __future__ import annotations

import base64
import json
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import venv
from pathlib import Path
from types import ModuleType
from collections.abc import Callable

import pytest

from test_install_engine_adoption import environment

PLUGIN = Path(__file__).resolve().parents[1]
SOURCE_ROOT = PLUGIN / "src"


def _procutil_src() -> Path:
    """Resolve `agent_procutil`'s `src/` for the fake-runtime `PYTHONPATH`
    below. `agent-procutil` is a `uv`-editable canonical reference in a dev
    checkout (vendor-pointer-generalization effort) -- no local copy under
    this plugin's own `libs/` at all -- so this falls back to the repo-root
    canonical `libs/agent-procutil/src`, mirroring the same local-copy/
    canonical-fallback pattern the install scripts use."""
    local = PLUGIN / "libs" / "agent-procutil" / "src"
    if local.is_dir():
        return local
    return PLUGIN.parents[1] / "libs" / "agent-procutil" / "src"
DEFAULT_FAKE_RUNTIME = (
    "import json, os, sys\n"
    "command = sys.argv[1] if len(sys.argv) > 1 else 'status'\n"
    "role = os.environ.get('AGENT_INDEX_ROLE')\n"
    "if command == 'role':\n"
    "    if '--json' in sys.argv:\n"
    "        print(json.dumps({'role': role, 'setup_required': False, "
    "'state': 'ready'}))\n"
    "    else:\n"
    "        print(role or 'unconfigured')\n"
    "elif command == 'status':\n"
    "    print(json.dumps({'schema':'agent-index.lifecycle',"
    "'schema_version':1,'version':'9.9.9','plugin':'agent-index',"
    "'state':'setup_required','setup_required':True,'configured':False,"
    "'role':None,'running':False,'runtime':{'state':'ready'}}))\n"
    "elif command in ('version', '--version'):\n"
    "    print('9.9.9')\n"
    "elif command == 'installer-readiness':\n"
    "    print(json.dumps({'schema':'copilot-extensions.module-readiness','version':1,"
    "'module':'agent-index/runtime','state':'configuration-empty','detail':'unconfigured fixture'}))\n"
)


def _qualify_probe(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema": "copilot-extensions.readiness-isolation", "version": 1,
        "plugin": "agent-index", "module": "agent_index",
    }), encoding="utf-8")


def _fixture_bootstrap_selector(scripts: Path) -> None:
    outputs = runpy.run_path(str(PLUGIN.parents[1] / "libs/payload-invocation/bootstrap_python.py"))[
        "expected_files"
    ](
        scripts.parent / "payload-invocation.json",
        {"bootstrapPython": "3.12.16", "bootstrapLauncher": "uv"},
    )
    for path, content in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    shutil.copy2(
        _procutil_src() / "agent_procutil/native_capture.sh", scripts / "native_capture.sh",
    )
    selector = scripts / "_bootstrap_python/select.sh"
    selector.write_text(
        "#!/bin/sh\nprintf '%s\\n' " + shlex.quote(sys.executable) + "\n",
        encoding="utf-8",
    )
    (selector.parent / "select.ps1").write_text(
        "'" + sys.executable.replace("'", "''") + "'\n", encoding="utf-8",
    )


@pytest.mark.parametrize("shell", ["bash", "powershell", "pwsh"])
@pytest.mark.parametrize("uv_available", [True, False])
def test_adopted_configuration_reader_ignores_path_python(
    tmp_path: Path, shell: str, uv_available: bool,
) -> None:
    if shell == "bash" and os.name == "nt" or shell == "powershell" and os.name != "nt":
        pytest.skip("This control requires the native shell")
    uv = shutil.which("uv")
    host = shutil.which("powershell.exe" if shell == "powershell" else shell)
    if not uv or not host:
        pytest.skip("This control requires uv and the addressed shell")
    selected = subprocess.run(
        [uv, "python", "find", "--no-project", "--system", "--managed-python",
         "--no-python-downloads", "cpython@3.12.16"],
        capture_output=True, text=True, timeout=15,
    )
    if selected.returncode:
        pytest.skip("This acquisition-free control requires prepared CPython 3.12.16")
    managed_root = subprocess.check_output(
        [uv, "python", "dir"], text=True, timeout=15,
    ).strip()
    script, env = _fixture(tmp_path, "bash" if shell == "bash" else "pwsh")
    policy = tmp_path / ".agent-worktrees" / "config.yaml"
    policy.parent.mkdir()
    policy.write_text(
        "description: >-\n"
        "  The owner's \"quoted\" setup guidance is ordinary prose.\n"
        "  It does not change repository state policy.\n"
        "stateless: false\nrequires_external_state_root: false\n",
        encoding="utf-8",
    )
    bootstrap = runpy.run_path(str(PLUGIN.parents[1] / "libs/payload-invocation/bootstrap_python.py"))
    outputs = bootstrap["expected_files"](
        script.parents[1] / "payload-invocation.json",
        {"bootstrapPython": "3.12.16", "bootstrapLauncher": "uv"},
    )
    for path, content in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    tools = tmp_path / "old-python-first"
    tools.mkdir()
    if os.name == "nt":
        (tools / "python.exe").write_bytes(b"PATH Python must not run")
    else:
        for name in ("python", "python3"):
            (tools / name).write_text("#!/bin/sh\nexit 98\n", encoding="utf-8")
            (tools / name).chmod(0o755)
        for name in (
            "bash", "dirname", "basename", "wc", "cat", "git", "id", "cut", "awk", "sed", "grep", "tr", "date",
            "mktemp", "mkfifo", "sleep", "rm", "rmdir",
        ):
            executable = shutil.which(name)
            assert executable
            shutil.copy2(executable, tools / name)
        getent = shutil.which("getent")
        if getent:
            shutil.copy2(getent, tools / "getent")
    if uv_available:
        shutil.copy2(uv, tools / Path(uv).name)
    old_python = os.environ.get("TEST_OLD_PYTHON")
    git = shutil.which("git")
    assert git
    env.update(
        PATH=os.pathsep.join(filter(None, (
            str(Path(old_python).parent) if old_python else "", str(tools),
            str(Path(git).parent) if os.name == "nt" else "",
        ))),
        AGENT_INDEX_REPO=str(tmp_path), UV_PYTHON_INSTALL_DIR=managed_root,
        UV_PYTHON_DOWNLOADS="never",
    )
    result = subprocess.run(
        [host, str(script), "installer-readiness"] if shell == "bash" else
        [host, "-NoProfile", "-File", str(script), "installer-readiness"],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=45,
    )
    if uv_available:
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout)["state"] == "configuration-empty"
        assert not result.stderr
    else:
        assert result.returncode != 0
        assert ("uv is unavailable" if shell == "bash" else "uv-not-on-path") in result.stderr
        assert not result.stdout


def test_installer_readiness_uses_supported_update_arguments() -> None:
    manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
    readiness = json.loads(
        (PLUGIN / "installer-readiness.json").read_text(encoding="utf-8")
    )
    runtime_module = next(
        (
            module
            for module in readiness["modules"]
            if module["id"] == "agent-index/runtime"
        ),
        None,
    )
    assert runtime_module is not None, (
        "installer-readiness must declare agent-index/runtime"
    )
    installer = runtime_module["installer"]

    # zeroDowntimeUpdate:true is now declared (agent-index's update path is
    # unconditionally cutover-driven; see docs/patterns/graceful-daemon-cutover.md).
    # installer-readiness's own declared invocation is a separate readiness-probe
    # concern and intentionally still doesn't pass the flag itself.
    assert manifest.get("zeroDowntimeUpdate") is True
    assert installer["windows"]["arguments"] == ["update"]
    assert installer["linux"]["arguments"] == ["update"]
    assert installer["wsl"]["arguments"] == ["update"]


def test_runtime_gates_serialize_provisioning() -> None:
    posix = (PLUGIN / "scripts" / "runtime-gate.sh").read_text(encoding="utf-8")
    powershell = (PLUGIN / "scripts" / "runtime-gate.ps1").read_text(
        encoding="utf-8"
    )
    assert 'flock 9' in posix
    assert 'mkdir "$PROVISION_LOCK_DIR"' in posix
    assert "[IO.File]::Open(" in powershell
    assert "[IO.FileShare]::None" in powershell


def test_posix_runtime_gate_supports_stock_macos_bash() -> None:
    posix = (PLUGIN / "scripts" / "runtime-gate.sh").read_text(encoding="utf-8")
    assert "mapfile" not in posix
    assert "while IFS= read -r field; do" in posix


def test_runtime_gates_use_validated_lock_reentry() -> None:
    posix = (PLUGIN / "scripts" / "runtime-gate.sh").read_text(encoding="utf-8")
    powershell = (PLUGIN / "scripts" / "runtime-gate.ps1").read_text(
        encoding="utf-8"
    )

    assert "lockReentry" in posix
    assert "lockReentry" in powershell
    assert "AGENT_INDEX_CELL_TRANSACTION_TOKEN:-" not in posix.split(
        "AGENT_RT_LOCK_REENTRY=", 1
    )[1].split("_runtime_state()", 1)[0]


def test_namespaced_session_entrypoints_are_inert() -> None:
    posix_gate = (PLUGIN / "scripts" / "runtime-gate.sh").read_text(
        encoding="utf-8"
    )
    powershell_gate = (PLUGIN / "scripts" / "runtime-gate.ps1").read_text(
        encoding="utf-8"
    )
    posix_hook = (PLUGIN / "scripts" / "ensure-service.sh").read_text(
        encoding="utf-8"
    )
    powershell_hook = (PLUGIN / "scripts" / "ensure-service.ps1").read_text(
        encoding="utf-8"
    )

    assert "__cell-service-ensure) exit 0" in posix_gate
    assert "@('__cell-bootstrap', '__cell-service-ensure')) { exit 0 }" in powershell_gate
    assert posix_hook.rstrip().endswith("exit 0")
    assert powershell_hook.rstrip().endswith("exit 0")
    assert "runtime-gate" not in posix_hook
    assert "runtime-gate" not in powershell_hook


def test_activation_import_checks_use_target_slot_python() -> None:
    posix = (PLUGIN / "scripts" / "install.sh").read_text(encoding="utf-8")
    powershell = (PLUGIN / "scripts" / "install.ps1").read_text(encoding="utf-8")
    posix_activate = posix.split("_versioned_activate() {", 1)[1].split(
        "_versioned_current() {", 1
    )[0]
    ps_activate = powershell.split("function Invoke-VersionedActivate {", 1)[1].split(
        "function Get-VersionedCurrent {", 1
    )[0]
    assert 'local py="$VENV_DIR/bin/python"' in posix_activate
    assert 'py="$LINK_DIR/bin/python"' not in posix_activate
    assert "$py = $VenvPython" in ps_activate
    assert "else { $LinkPython }" not in ps_activate


def _fixture(
    tmp_path: Path, shell: str, *, native_configuration_owner: bool = True,
    runtime_python: Path | None = None,
) -> tuple[Path, dict[str, str]]:
    subprocess.run(
        ["git", "init", "--quiet", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    config = tmp_path / ".agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "corpus:\n  sources:\n    - name: git:test\n",
        encoding="utf-8",
    )
    payload = tmp_path / f"payload-{shell}"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy2(
        PLUGIN / "scripts" / "versioned_runtime_probe.py",
        scripts / "versioned_runtime_probe.py",
    )
    shutil.copytree(
        PLUGIN / "scripts" / "configuration-layers",
        scripts / "configuration-layers",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    _qualify_probe(payload / "readiness-isolation.json")
    shutil.copytree(
        SOURCE_ROOT, payload / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    if not native_configuration_owner:
        # Synthetic dispatcher receipts do not qualify the independent preference owner.
        layers = payload / "src" / "agent_index" / "configuration_layers.py"
        layers.write_text(
            layers.read_text(encoding="utf-8")
            + "\ndef owner_report(*args, **kwargs):\n    return None\n",
            encoding="utf-8",
        )
    (payload / "pyproject.toml").write_text(
        '[project]\nname = "agent-index"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )
    (scripts / "cell-runtime.py").write_text(
        "import json, os, sys\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'launch-validate':\n"
        "    print(json.dumps({'status': 'ready', "
        "'runtimeVersion': '9.9.9+host', "
        "'interpreter': os.environ.get('TEST_PYTHON')}))\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    env = environment(tmp_path)
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env["PATH"]
    env["AGENT_INDEX_HOME"] = str(tmp_path / f"home-{shell}")
    env["USERPROFILE"] = str(tmp_path)
    env["PYTHONPATH"] = os.pathsep.join(
        (
            str(SOURCE_ROOT),
            str(_procutil_src()),
            str(PLUGIN / "libs" / "zdd" / "src"),
        )
    )
    env.pop("AGENT_INDEX_ROLE", None)
    env.pop("AGENT_INDEX_CONFIG", None)
    env.pop("AGENT_INDEX_EFFECTIVE_CONFIG", None)
    env.pop("AGENT_INDEX_CONFIG_DATA_B64", None)
    env.pop("AGENT_INDEX_REPO", None)
    shutil.copy2(
        PLUGIN / "scripts" / "resolve_effective_config.py",
        scripts / "resolve_effective_config.py",
    )
    for name in ("config_commands.py", "resolve_effective_probe.py", "config_schema.py", "config_yaml.py"):
        shutil.copy2(PLUGIN / "scripts" / name, scripts / name)
    shutil.copy2(
        PLUGIN / "scripts" / "resolve-activation-role.py",
        scripts / "resolve-activation-role.py",
    )
    if shell == "bash":
        shutil.copy2(PLUGIN / "scripts" / "runtime-gate.sh", scripts / "runtime-gate.sh")
        _fixture_bootstrap_selector(scripts)
        context_dir = scripts / "installation-context"
        context_dir.mkdir()
        shutil.copy2(
            PLUGIN / "scripts" / "installation-context" / "json-query.awk",
            context_dir / "json-query.awk",
        )
        (context_dir / "installation-context.sh").write_text(
            """#!/usr/bin/env bash
set -eu
if [[ "$1" == status ]]; then
  if [[ -n "${TEST_INSTALLATION_STATUS:-}" ]]; then
    printf '%s\\n' "$TEST_INSTALLATION_STATUS"
  else
    printf '%s\\n' '{"status":"ready","reason":"policy-default-false","actualMode":"legacy","desiredMode":"legacy","policy":{"state":"valid","enabled":false},"installationMode":{"marketplaces":{}}}'
  fi
  exit 0
fi
root="${TEST_CELL_ROOT:?}"
printf '{"pluginRoot":"%s","versionsRoot":"%s/versions","snapshotsRoot":"%s/snapshots","stateRoot":"%s/state","runRoot":"%s/run","logsRoot":"%s/logs","cacheRoot":"%s/cache","namespaceGeneration":1,"generation":1}\\n' "$root" "$root" "$root" "$root" "$root" "$root" "$root"
""",
            encoding="utf-8",
        )
        (scripts / "resolve-runtime.sh").write_text(
            'AGENT_RT_PY="${TEST_PYTHON:-}"\n', encoding="utf-8"
        )
        env["AGENT_INDEX_HOME"] = Path(env["AGENT_INDEX_HOME"]).as_posix()
        env["PYTHONPATH"] = ":".join(
            (
                SOURCE_ROOT.as_posix(),
                _procutil_src().as_posix(),
                (PLUGIN / "libs" / "zdd" / "src").as_posix(),
            )
        )
        env["TEST_PYTHON"] = (
            runtime_python if runtime_python is not None
            else _fake_runtime(tmp_path, DEFAULT_FAKE_RUNTIME)
        ).as_posix()
        return scripts / "runtime-gate.sh", env
    shutil.copy2(PLUGIN / "scripts" / "runtime-gate.ps1", scripts / "runtime-gate.ps1")
    _fixture_bootstrap_selector(scripts)
    context_dir = scripts / "installation-context"
    context_dir.mkdir()
    (context_dir / "installation-context.ps1").write_text(
        """$ErrorActionPreference = 'Stop'
if ($args[0] -eq 'status') {
    if ($env:TEST_INSTALLATION_STATUS) {
        Write-Output $env:TEST_INSTALLATION_STATUS
    } else {
        [ordered]@{
            status = 'ready'
            reason = 'policy-default-false'
            actualMode = 'legacy'
            desiredMode = 'legacy'
            policy = [ordered]@{ state = 'valid'; enabled = $false }
            installationMode = [ordered]@{ marketplaces = [ordered]@{} }
        } | ConvertTo-Json -Compress -Depth 4
    }
    exit 0
}
$root = $env:TEST_CELL_ROOT
[ordered]@{
    pluginRoot = $root
    versionsRoot = Join-Path $root 'versions'
    snapshotsRoot = Join-Path $root 'snapshots'
    stateRoot = Join-Path $root 'state'
    runRoot = Join-Path $root 'run'
    logsRoot = Join-Path $root 'logs'
    cacheRoot = Join-Path $root 'cache'
    namespaceGeneration = 1
    generation = 1
} | ConvertTo-Json -Compress
""",
        encoding="utf-8",
    )
    (scripts / "resolve-runtime.ps1").write_text(
        "$AgentRtPy = $env:TEST_PYTHON\n", encoding="utf-8"
    )
    env["TEST_PYTHON"] = str(
        runtime_python if runtime_python is not None
        else _fake_runtime(tmp_path, DEFAULT_FAKE_RUNTIME)
    )
    return scripts / "runtime-gate.ps1", env


def _configure_repository_role(root: Path, env: dict[str, str], role: str) -> None:
    machine = "fixture-local"
    indexer = machine if role == "host" else "fixture-remote"
    config = root / ".copilot-extensions" / "agent-index" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        f"indexers:\n  - machine: {indexer}\n    ssh: fixture-indexer\n",
        encoding="utf-8",
    )
    env["AGENT_INDEX_MACHINE"] = machine
    env["AGENT_INDEX_ROLE"] = role


@pytest.mark.skipif(os.name == "nt", reason="Native POSIX gate")
def test_posix_readiness_parser_never_imports_checkout_json(tmp_path: Path) -> None:
    script, env = _fixture(tmp_path, "bash")
    (tmp_path / ".agent-index" / "config.yaml").unlink()
    marker = tmp_path / "shadow-json-executed"
    (tmp_path / "json.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
        "raise RuntimeError('checkout json imported')\n", encoding="utf-8",
    )
    result = _run("bash", script, env, "installer-readiness", cwd=tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["state"] == "configuration-empty"
    assert not marker.exists()
    assert not list(tmp_path.glob("__pycache__/*.pyc"))


def _run(
    shell: str,
    script: Path,
    env: dict[str, str],
    *args: str,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    run_cwd = cwd or script.parents[2]
    if shell == "bash":
        if os.name == "nt":
            pytest.skip("POSIX runtime-gate test")
        return subprocess.run(
            ["bash", script.as_posix(), *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=run_cwd,
        )
    executable = (
        shutil.which("powershell.exe")
        if shell == "powershell"
        else shutil.which("pwsh")
    )
    if not executable:
        pytest.skip(f"{shell} is not installed")
    return subprocess.run(
        [executable, "-NoProfile", "-File", str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=run_cwd,
    )


def _fake_runtime(
    tmp_path: Path,
    main_source: str,
    *,
    runtime_root: Path | None = None,
) -> Path:
    slot = (runtime_root or (tmp_path / "fake-runtime")) / "versions" / "9.9.9"
    interpreter = (
        slot / "Scripts" / "python.exe"
        if os.name == "nt"
        else slot / "bin" / "python"
    )
    if not interpreter.is_file():
        venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(slot)
    site_result = subprocess.run(
        [
            str(interpreter),
            "-I",
            "-X",
            "utf8",
            "-c",
            (
                "import site; print(next(p for p in site.getsitepackages() "
                "if p.endswith(('site-packages','dist-packages'))))"
            ),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    package = Path(site_result.stdout.strip()) / "agent_index"
    if package.exists():
        shutil.rmtree(package)
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(main_source, encoding="utf-8")
    _qualify_probe(slot / "share" / "copilot-extensions" / "agent_index" / "readiness-isolation.json")
    return interpreter


def _real_setup_runtime(
    tmp_path: Path,
    runtime_root: Path,
    role: str,
) -> Path:
    slot = runtime_root / "versions" / f"9.9.9+{role}"
    interpreter = (
        slot / "Scripts" / "python.exe"
        if os.name == "nt"
        else slot / "bin" / "python"
    )
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(slot)
    site_result = subprocess.run(
        [
            str(interpreter),
            "-I",
            "-X",
            "utf8",
            "-c",
            (
                "import site; print(next(p for p in site.getsitepackages() "
                "if p.endswith(('site-packages','dist-packages'))))"
            ),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    site_packages = Path(site_result.stdout.strip())
    shutil.copytree(
        SOURCE_ROOT / "agent_index",
        site_packages / "agent_index",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    # This setup CLI shares the dispatch fixture's synthetic receipt boundary.
    layers = site_packages / "agent_index" / "configuration_layers.py"
    layers.write_text(
        layers.read_text(encoding="utf-8")
        + "\ndef owner_report(*args, **kwargs):\n    return None\n",
        encoding="utf-8",
    )
    dependency_paths = {
        str(Path(value).resolve())
        for value in sys.path
        if value
        and Path(value).is_dir()
        and (
            "site-packages" in Path(value).parts
            or "dist-packages" in Path(value).parts
        )
    }
    dependency_paths.update(
        {
            str(_procutil_src().resolve()),
            str((PLUGIN / "libs" / "zdd" / "src").resolve()),
            str((PLUGIN / "scripts" / "configuration-layers" / "src").resolve()),
        }
    )
    (site_packages / "test-runtime-dependencies.pth").write_text(
        "".join(f"{value}\n" for value in sorted(dependency_paths)),
        encoding="utf-8",
    )
    torch = site_packages / "torch"
    torch.mkdir()
    (torch / "__init__.py").write_text(
        "class _Cuda:\n"
        "    @staticmethod\n"
        "    def is_available():\n"
        "        return False\n"
        "cuda = _Cuda()\n",
        encoding="utf-8",
    )
    (site_packages / "sitecustomize.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "capture = os.environ.get('TEST_SETUP_ROLE_CAPTURE')\n"
        "if capture and 'setup' in sys.argv:\n"
        "    Path(capture).write_text("
        "os.environ.get('AGENT_INDEX_ROLE', '<unset>'), encoding='utf-8')\n",
        encoding="utf-8",
    )
    return interpreter


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize(
    ("setup_args", "expected_role", "expected_indexer"),
    [
        (("--single", "--force"), "host", "local-box"),
        (("--indexer", "remote-box", "--ssh", "remote-ssh"), "client", "remote-box"),
    ],
    ids=["single", "indexer"],
)
def test_fresh_namespaced_setup_reaches_role_writing(
    tmp_path: Path,
    shell: str,
    setup_args: tuple[str, ...],
    expected_role: str,
    expected_indexer: str,
) -> None:
    if shell == "bash" and (os.name == "nt" or shutil.which("bash") is None):
        pytest.skip("POSIX runtime-gate test")
    script, env = _fixture(tmp_path, shell, native_configuration_owner=False)
    cell_root = tmp_path / "cell" / "plugins" / "agent-index"
    context = cell_root / "install.json"
    context.parent.mkdir(parents=True)
    context.write_text("{}\n", encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    capture = tmp_path / "setup-role.txt"
    provisioned_role = cell_root / "provisioned-role.txt"
    runtime = _real_setup_runtime(tmp_path, cell_root, expected_role)
    cell_runtime = script.parent / "cell-runtime.py"
    cell_runtime.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "root = Path(os.environ['TEST_CELL_ROOT'])\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'launch-validate':\n"
        "    marker = root / 'provisioned-role.txt'\n"
        "    if not marker.is_file():\n"
        "        print(json.dumps({'status': 'absent', 'runtimeVersion': None, "
        "'interpreter': None}))\n"
        "        raise SystemExit(0)\n"
        "    role = os.environ.get('AGENT_INDEX_ROLE', '')\n"
        "    if marker.read_text(encoding='utf-8').strip() != role:\n"
        "        raise SystemExit(1)\n"
        "    print(json.dumps({'status': 'ready', "
        "'runtimeVersion': f'9.9.9+{role}', "
        "'interpreter': os.environ['TEST_PYTHON']}))\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(0)\n",
        encoding="utf-8",
    )
    if shell == "bash":
        installer = script.parent / "install.sh"
        installer.write_text(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            "[ \"${1:-}\" = cell-provision ] || exit 2\n"
            "printf '%s\\n' \"${AGENT_INDEX_ROLE:-}\" > "
            "\"$TEST_CELL_ROOT/provisioned-role.txt\"\n",
            encoding="utf-8",
            newline="\n",
        )
        installer.chmod(0o700)
        env["TEST_PYTHON"] = runtime.as_posix()
        env["TEST_CELL_ROOT"] = cell_root.as_posix()
    else:
        (script.parent / "install.ps1").write_text(
            "param([string]$Action)\n"
            "if ($Action -cne 'cell-provision') { exit 2 }\n"
            "[IO.Directory]::CreateDirectory($env:TEST_CELL_ROOT) | Out-Null\n"
            "[IO.File]::WriteAllText(\n"
            "    (Join-Path $env:TEST_CELL_ROOT 'provisioned-role.txt'),\n"
            "    [string]$env:AGENT_INDEX_ROLE\n"
            ")\n"
            "exit 0\n",
            encoding="utf-8",
        )
        env["TEST_PYTHON"] = str(runtime)
        env["TEST_CELL_ROOT"] = str(cell_root)
    env.update(
        {
            "COPILOT_EXTENSIONS_CONTEXT": str(context),
            "AGENT_INDEX_MACHINE": "local-box",
            "TEST_SETUP_ROLE_CAPTURE": str(capture),
            "TEST_INSTALLATION_STATUS": json.dumps(
                {
                    "status": "ready",
                    "reason": "namespaced-active",
                    "actualMode": "namespaced",
                    "desiredMode": "namespaced",
                    "context": str(context),
                    "marketplaceId": "example--1234",
                    "policy": {"state": "valid", "enabled": True},
                }
            ),
        }
    )

    result = _run(
        shell,
        script,
        env,
        "setup",
        *setup_args,
        "--repo",
        str(repo),
        "--yes",
        "--json",
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["role"] == expected_role
    assert payload["indexer"] == expected_indexer
    assert capture.read_text(encoding="utf-8") == expected_role
    assert provisioned_role.read_text(encoding="utf-8").strip() == expected_role
    machine_config = cell_root / "config" / "config.yaml"
    assert f"role: {expected_role}" in machine_config.read_text(encoding="utf-8")
    repo_config = repo / ".copilot-extensions" / "agent-index" / "config.yaml"
    assert f"machine: {expected_indexer}" in repo_config.read_text(encoding="utf-8")


@pytest.mark.parametrize("shell", ["bash", "powershell"])
def test_bootstrap_does_not_import_any_runtime_or_repo_shadow(
    tmp_path: Path,
    shell: str,
) -> None:
    if shell == "bash":
        if os.name == "nt":
            pytest.skip("POSIX bootstrap probe test")
        executable = shutil.which("bash")
        if executable is None:
            pytest.skip("bash is unavailable")
    else:
        executable = shutil.which("powershell.exe") or shutil.which("pwsh")
        if executable is None:
            pytest.skip("PowerShell is unavailable")

    payload = tmp_path / f"payload-{shell}"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    suffix = "sh" if shell == "bash" else "ps1"
    _fixture_bootstrap_selector(scripts)
    bootstrap = scripts / f"bootstrap-check.{suffix}"
    shutil.copy2(PLUGIN / "scripts" / bootstrap.name, bootstrap)
    shutil.copy2(PLUGIN / "scripts" / f"bootstrap-killswitch-guard.{suffix}", scripts)
    shutil.copy2(PLUGIN / "scripts" / f"runtime-gate.{suffix}", scripts)
    for name in (
        "resolve_effective_config.py", "resolve_effective_probe.py",
        "config_commands.py", "resolve-activation-role.py", "config_schema.py", "config_yaml.py",
    ):
        shutil.copy2(PLUGIN / "scripts" / name, scripts)
    plugin_name = "agent-index-bootstrap-probe"
    (payload / "plugin.json").write_text(
        json.dumps({"name": plugin_name}),
        encoding="utf-8",
    )
    (payload / "pyproject.toml").write_text(
        '[project]\nname = "agent-index"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )

    profile = tmp_path / f"profile-{shell}"
    install = profile / f".{plugin_name}"
    slot = install / "versions" / "9.9.9"
    profile.mkdir()
    slot.parent.mkdir(parents=True)
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(slot)
    interpreter = (
        slot / "Scripts" / "python.exe"
        if os.name == "nt"
        else slot / "bin" / "python"
    )
    site_result = subprocess.run(
        [
            str(interpreter),
            "-I",
            "-X",
            "utf8",
            "-c",
            (
                "import site; print(next(p for p in site.getsitepackages() "
                "if p.endswith(('site-packages','dist-packages'))))"
            ),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    selected_marker = tmp_path / f"selected-{shell}"
    selected_package = Path(site_result.stdout.strip()) / "agent_index"
    selected_package.mkdir()
    (selected_package / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(selected_marker)!r}).write_text('ok')\n",
        encoding="utf-8",
    )

    (install / "config.yaml").write_text("role: host\n", encoding="utf-8")
    (install / "deploy-manifest.json").write_text(
        json.dumps({"source": {"version": "9.9.9"}}),
        encoding="utf-8",
    )
    (install / "current-version").write_text("9.9.9\n", encoding="utf-8")
    if shell == "bash":
        (scripts / "resolve-runtime.sh").write_text(
            f"AGENT_RT_PY={shlex.quote(str(interpreter))}\n",
            encoding="utf-8",
        )
        command = [executable, str(bootstrap)]
    else:
        quoted = str(interpreter).replace("'", "''")
        (scripts / "resolve-runtime.ps1").write_text(
            f"$AgentRtPy = '{quoted}'\n",
            encoding="utf-8",
        )
        command = [
            executable,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(bootstrap),
        ]

    malicious_repo = tmp_path / f"repo-{shell}"
    shadow = malicious_repo / "agent_index"
    shadow.mkdir(parents=True)
    shadow_marker = tmp_path / f"shadow-{shell}"
    (shadow / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(shadow_marker)!r}).write_text('bad')\n",
        encoding="utf-8",
    )
    environment = {
        **os.environ,
        "HOME": str(profile),
        "USERPROFILE": str(profile),
        "AGENT_INDEX_ROLE": "host",
        "PYTHONPATH": str(malicious_repo),
        "BOOTSTRAP_KILLSWITCH_STATE_FILE": str(profile / "bootstrap-killswitch.json"),
        "PYTHONUTF8": "1",
    }
    environment.pop("COPILOT_EXTENSIONS_CONTEXT", None)

    result = subprocess.run(
        command,
        cwd=malicious_repo,
        env=environment,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert not selected_marker.exists()
    assert not shadow_marker.exists()


def test_coordinator_python_invocations_force_utf8() -> None:
    coordinator = (PLUGIN / "scripts" / "cell-runtime.py").read_text(
        encoding="utf-8"
    )
    posix_installer = (PLUGIN / "scripts" / "install.sh").read_text(
        encoding="utf-8"
    )
    powershell_installer = (PLUGIN / "scripts" / "install.ps1").read_text(
        encoding="utf-8"
    )

    assert '"-I",\n        "-X",\n        "utf8"' in coordinator
    assert 'exec "$CELL_PYTHON" -I -X utf8' in posix_installer
    assert "& $cellPython -I -B -X utf8 @cellArgs" in powershell_installer
    assert 'unset PYTHONPATH PYTHONHOME\n    cd "$HOME"' in posix_installer
    assert "Remove-Item Env:PYTHONHOME" in powershell_installer
    assert "Set-Location -LiteralPath $env:USERPROFILE" in powershell_installer
    assert "[IO.Directory]::SetCurrentDirectory($PluginDir)" not in powershell_installer


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell 5 test")
def test_windows_powershell5_dispatches_from_non_ascii_path(
    tmp_path: Path,
) -> None:
    if shutil.which("powershell.exe") is None:
        pytest.skip("Windows PowerShell 5 is unavailable")
    unicode_root = tmp_path / "célula-索引"
    script, env = _fixture(unicode_root, "powershell", native_configuration_owner=False)
    cell_root = unicode_root / "célula" / "plugins" / "agent-index"
    context = cell_root / "install.json"
    context.parent.mkdir(parents=True)
    context.write_text("{}\n", encoding="utf-8")
    env["COPILOT_EXTENSIONS_CONTEXT"] = str(context)
    _configure_repository_role(unicode_root, env, "host")
    env["TEST_CELL_ROOT"] = str(cell_root)
    env["TEST_INSTALLATION_STATUS"] = json.dumps(
        {
            "status": "ready",
            "reason": "namespaced-active",
            "actualMode": "namespaced",
            "desiredMode": "namespaced",
            "context": str(context),
            "marketplaceId": "example--1234",
            "policy": {"state": "valid", "enabled": True},
        }
    )
    captured = unicode_root / "capturé.json"
    env["TEST_PYTHON"] = str(
        _fake_runtime(
            unicode_root,
            "import json, os\n"
            "from pathlib import Path\n"
            f"Path({str(captured)!r}).write_text(json.dumps({{\n"
            "  'context': os.environ.get('COPILOT_EXTENSIONS_CONTEXT'),\n"
            "  'home': os.environ.get('AGENT_INDEX_HOME'),\n"
            "}, ensure_ascii=False), encoding='utf-8')\n",
            runtime_root=cell_root,
        )
    )
    shadow = unicode_root / "repo-shadow" / "agent_index"
    shadow.mkdir(parents=True)
    sentinel = unicode_root / "shadow-ran"
    (shadow / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('bad')\n",
        encoding="utf-8",
    )
    env["PYTHONPATH"] = str(shadow.parent)

    result = _run("powershell", script, env, "capture")

    assert result.returncode == 0, result.stderr
    values = json.loads(captured.read_text(encoding="utf-8"))
    assert values == {"context": str(context), "home": str(cell_root)}
    assert not sentinel.exists()


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_inactive_repository_blocks_before_runtime_mutation(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    (tmp_path / ".agent-index" / "config.yaml").unlink()
    env["TEST_PYTHON"] = ""
    home = Path(env["AGENT_INDEX_HOME"])

    status = _run(shell, script, env, "status")
    search = _run(shell, script, env, "search", "anything", "--json")

    assert status.returncode == 0, status.stderr
    assert json.loads(status.stdout)["state"] == "inactive"
    assert search.returncode == 2
    assert json.loads(search.stdout)["state"] == "inactive"
    assert not home.exists()


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_forwarded_config_allows_remote_host_dispatch(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    (tmp_path / ".agent-index" / "config.yaml").unlink()
    env["AGENT_INDEX_CONFIG_DATA_B64"] = base64.urlsafe_b64encode(
        json.dumps({"indexers": [{"machine": "remote-host"}]}).encode("utf-8")
    ).decode("ascii")
    env["AGENT_INDEX_MACHINE"] = "remote-host"
    env["TEST_PYTHON"] = ""

    result = _run(shell, script, env, "role", "--json")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["role"] == "host"


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_forwarded_read_never_provisions_missing_host_runtime(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    (tmp_path / ".agent-index" / "config.yaml").unlink()
    env["AGENT_INDEX_CONFIG_DATA_B64"] = base64.urlsafe_b64encode(
        json.dumps({"indexers": [{"machine": "remote-host"}]}).encode("utf-8")
    ).decode("ascii")
    env["AGENT_INDEX_MACHINE"] = "remote-host"
    env["TEST_PYTHON"] = ""
    home = Path(env["AGENT_INDEX_HOME"])

    result = _run(shell, script, env, "search", "anything", "--json")

    assert result.returncode == 1, result.stderr
    payload = json.loads(result.stdout)
    assert payload["state"] == "runtime_unavailable"
    assert payload["role"] == "host"
    assert not home.exists()


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_installer_readiness_never_provisions_at_session_start(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    env["TEST_PYTHON"] = ""
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    home = Path(env["AGENT_INDEX_HOME"])

    result = _run(shell, script, env, "installer-readiness")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["state"] == "configuration-empty"
    assert payload["detail"]
    assert "::agent-provisioning::" not in result.stdout + result.stderr
    assert not home.exists()
    assert not list(script.parent.parent.rglob("__pycache__"))


@pytest.mark.parametrize("shell", ["bash", "powershell", "pwsh"])
@pytest.mark.parametrize("qualification", ["bootstrap-missing", "payload-missing", "runtime-missing", "qualified"])
def test_readiness_qualifies_early_readers_and_runtime_before_import(
    tmp_path: Path, shell: str, qualification: str,
) -> None:
    script, env = _fixture(tmp_path, shell, native_configuration_owner=False)
    python = Path(env["TEST_PYTHON"])
    runtime = python.parent.parent
    package = next(runtime.rglob("agent_index/__init__.py"))
    imported = tmp_path / "runtime-imported"
    package.write_text(
        f"from pathlib import Path\nPath({str(imported)!r}).touch()\n", encoding="utf-8",
    )
    (package.parent / "__main__.py").write_text(
        "import json, os, sys\n"
        "assert (sys.flags.isolated, sys.flags.dont_write_bytecode) == (1, 1)\n"
        "assert os.environ['COPILOT_EXTENSIONS_READONLY_PROBE'] == 'isolated-imports-v1'\n"
        "print(json.dumps({'state':'configuration-empty','cwd':os.getcwd()}))\n",
        encoding="utf-8",
    )
    early = tmp_path / "early-reader-executed"
    reader = script.parent / "resolve_effective_config.py"
    reader.write_text(reader.read_text(encoding="utf-8").replace(
        "from __future__ import annotations",
        "from __future__ import annotations\n"
        f"from pathlib import Path\nPath({str(early)!r}).touch()",
    ), encoding="utf-8")
    if qualification == "bootstrap-missing":
        (script.parent / "versioned_runtime_probe.py").unlink()
    elif qualification == "payload-missing":
        (script.parent.parent / "readiness-isolation.json").unlink()
    elif qualification == "runtime-missing":
        (runtime / "share" / "copilot-extensions" / "agent_index" / "readiness-isolation.json").unlink()
    shadow = tmp_path / "shadow-imported"
    (tmp_path / "agent_index.py").write_text(
        f"from pathlib import Path\nPath({str(shadow)!r}).touch()\n", encoding="utf-8",
    )
    result = _run(shell, script, env, "installer-readiness", cwd=tmp_path)
    observed = json.loads(result.stdout)
    if qualification == "qualified":
        assert result.returncode == 0, result.stderr
        assert observed["state"] == "configuration-empty"
        assert Path(observed["cwd"]) == tmp_path
        assert imported.exists()
    else:
        assert result.returncode == 126, result.stderr
        assert observed["schema"] == "copilot-extensions.probe-compatibility"
        assert observed["status"] == "unknown"
        assert not imported.exists()
    assert early.exists() is (qualification not in {"bootstrap-missing", "payload-missing"})
    assert not shadow.exists()
    assert not list(script.parent.parent.rglob("*.pyc"))
    assert not list(runtime.rglob("*.pyc"))


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_status_without_runtime_is_non_mutating_setup_required(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    env["TEST_PYTHON"] = ""
    home = Path(env["AGENT_INDEX_HOME"])

    result = _run(shell, script, env, "status")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["state"] == "setup_required"
    assert payload["runtime"]["state"] == "absent"
    assert payload["schema_version"] == 1
    assert payload["version"] == "9.9.9"
    assert not home.exists()


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("runtime_state", ["stamped", "broken"])
def test_status_classifies_non_runnable_runtime(
    tmp_path: Path, shell: str, runtime_state: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    env["TEST_PYTHON"] = ""
    home = Path(env["AGENT_INDEX_HOME"])
    home.mkdir(parents=True)
    if runtime_state == "stamped":
        (home / "payload-dir").write_text("payload", encoding="utf-8")
    else:
        (home / "current-version").write_text("1.0.0\n", encoding="utf-8")
        slot = home / "versions" / "1.0.0"
        slot.mkdir(parents=True)
        (slot / "python-placeholder").write_text("", encoding="utf-8")

    result = _run(shell, script, env, "status")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["runtime"]["state"] == runtime_state
    assert payload["setup_required"] is True


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_complete_runtime_without_role_reports_setup_required(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)

    result = _run(shell, script, env, "status")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["state"] == "setup_required"
    assert payload["runtime"]["state"] == "ready"


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_operational_command_without_role_is_blocked(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)

    result = _run(shell, script, env, "search", "anything", "--json")

    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["state"] == "setup_required"


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_configured_role_with_missing_runtime_is_not_called_dormant(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    env["TEST_PYTHON"] = ""
    _configure_repository_role(tmp_path, env, "client")

    result = _run(shell, script, env, "status")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["state"] == "runtime_unavailable"
    assert payload["setup_required"] is False
    assert payload["role"] == "client"


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("role", ["client", "host"])
def test_configured_roles_are_reported_without_mutation(
    tmp_path: Path, shell: str, role: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    _configure_repository_role(tmp_path, env, role)

    result = _run(shell, script, env, "role", "--json")

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload == {"role": role, "setup_required": False, "state": "ready"}


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("role", ["client", "host"])
def test_stdio_mcp_never_provisions_missing_runtime(tmp_path: Path, shell: str, role: str) -> None:
    script, env = _fixture(tmp_path, shell)
    env["TEST_PYTHON"] = ""
    _configure_repository_role(tmp_path, env, role)
    result = _run(shell, script, env, "mcp")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "this command cannot provision a runtime" in result.stderr
    assert "::agent-provisioning::" not in result.stderr


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_noninteractive_setup_requires_explicit_role(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    env["TEST_PYTHON"] = ""

    result = _run(shell, script, env, "setup", "--yes", "--json")

    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["state"] == "setup_required"
    assert "explicit role choice" in payload["error"]
    assert "setup --single --yes" in payload["setup"]["noninteractive"][0]


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_authored_indexers_do_not_replace_noninteractive_setup_choice(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    env["TEST_PYTHON"] = ""
    repo = tmp_path / "repo"
    config = repo / ".agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("indexers:\n  - machine: box-a\n", encoding="utf-8")

    result = _run(
        shell, script, env, "setup", "--yes", "--repo", str(repo), "--json"
    )

    assert result.returncode == 2
    payload = json.loads(result.stdout)
    assert payload["state"] == "setup_required"


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("indexer_args", [["--indexer"], ["--indexer", "--yes"], ["--indexer="]])
def test_missing_indexer_value_does_not_provision(
    tmp_path: Path, shell: str, indexer_args: list[str]
) -> None:
    if shell == "bash" and shutil.which("bash") is None:
        pytest.skip("bash is not installed")
    script, env = _fixture(tmp_path, shell)
    env["TEST_PYTHON"] = ""
    home = Path(env["AGENT_INDEX_HOME"])

    result = _run(shell, script, env, "setup", *indexer_args, "--yes", "--json")

    assert result.returncode == 2
    assert json.loads(result.stdout)["state"] == "setup_required"
    assert not (home / "versions").exists()


@pytest.mark.parametrize("explicit_false", [False, True])
def test_real_resolver_absent_or_explicit_false_preserves_legacy(
    tmp_path: Path, explicit_false: bool
) -> None:
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("pwsh is not installed")
    payload = tmp_path / "payload"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    (payload / "pyproject.toml").write_text(
        '[project]\nname = "agent-index"\nversion = "9.9.9"\n',
        encoding="utf-8",
    )
    shutil.copy2(PLUGIN / "scripts" / "runtime-gate.ps1", scripts / "runtime-gate.ps1")
    _fixture_bootstrap_selector(scripts)
    shutil.copy2(
        PLUGIN / "scripts" / "resolve_effective_config.py",
        scripts / "resolve_effective_config.py",
    )
    for name in ("config_commands.py", "resolve_effective_probe.py", "config_schema.py", "config_yaml.py"):
        shutil.copy2(PLUGIN / "scripts" / name, scripts)
    shutil.copy2(
        PLUGIN / "scripts" / "resolve-activation-role.py",
        scripts / "resolve-activation-role.py",
    )
    shutil.copytree(
        PLUGIN / "scripts" / "installation-context",
        scripts / "installation-context",
    )
    shutil.copytree(
        SOURCE_ROOT, payload / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copytree(
        PLUGIN / "scripts" / "configuration-layers", scripts / "configuration-layers",
    )
    (scripts / "resolve-runtime.ps1").write_text(
        "$AgentRtPy = $null\n",
        encoding="utf-8",
    )
    profile = tmp_path / "profile"
    profile.mkdir()
    if explicit_false:
        policy = profile / ".copilot-extensions" / "installation-mode.json"
        policy.parent.mkdir()
        policy.write_text(
            json.dumps(
                {
                    "schema": "copilot-extensions.installation-mode",
                    "version": 1,
                    "installationMode": {"enabled": False},
                }
            ),
            encoding="utf-8",
        )
    legacy = tmp_path / "legacy"
    subprocess.run(
        ["git", "init", "--quiet", str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    active = tmp_path / ".agent-index" / "config.yaml"
    active.parent.mkdir()
    active.write_text(
        "corpus:\n  sources:\n    - name: git:test\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "USERPROFILE": str(profile),
        "HOME": str(profile),
        "AGENT_INDEX_HOME": str(legacy),
        "AGENT_INDEX_NO_SELFPROVISION": "1",
    }
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)

    result = subprocess.run(
        [pwsh, "-NoProfile", "-File", str(scripts / "runtime-gate.ps1"), "status"],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["state"] == "setup_required"
    assert not legacy.exists()
    assert not (profile / ".copilot-extensions" / "marketplaces").exists()


def test_posix_existing_regular_policy_is_not_treated_as_absent(
    tmp_path: Path,
) -> None:
    if os.name == "nt" or shutil.which("bash") is None:
        pytest.skip("POSIX runtime-gate test")
    script, env = _fixture(tmp_path, "bash")
    assert (
        'if [ -e "$POLICY" ] || [ -L "$POLICY" ]; then\n'
        "    POLICY_PRESENT=1\n"
        "fi"
    ) in script.read_text(encoding="utf-8")
    profile = tmp_path / "profile"
    policy = profile / ".copilot-extensions" / "installation-mode.json"
    policy.parent.mkdir(parents=True)
    policy.write_text("{}\n", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    getent = fake_bin / "getent"
    getent.write_text(
        "#!/bin/sh\n"
        'printf "tester:x:1:1::%s:/bin/sh\\n" "$TEST_PROFILE_HOME"\n',
        encoding="utf-8",
        newline="\n",
    )
    getent.chmod(0o700)
    env["PATH"] = f"{fake_bin.as_posix()}:{env.get('PATH', '')}"
    env["TEST_PROFILE_HOME"] = profile.as_posix()
    env["TEST_INSTALLATION_STATUS"] = json.dumps(
        {
            "status": "provenance-blocked",
            "reason": "policy-invalid",
            "actualMode": "legacy",
            "desiredMode": "namespaced",
            "policy": {"state": "invalid", "enabled": False},
            "installationMode": {"marketplaces": {}},
        }
    )

    result = _run("bash", script, env, "status", cwd=tmp_path)

    assert result.returncode == 126
    assert "installation context blocks invocation" in result.stderr


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("migration-required", "legacy-state-present"),
        ("maintenance", "plugin-maintenance"),
        ("orphaned-transfer", "legacy-ownership-orphaned"),
        ("provenance-blocked", "context-plugin-mismatch"),
        ("revalidation-required", "install-generation-changed"),
    ],
)
def test_blocked_installation_states_never_fall_back_to_legacy(
    tmp_path: Path, status: str, reason: str
) -> None:
    script, env = _fixture(tmp_path, "pwsh", native_configuration_owner=False)
    env["TEST_INSTALLATION_STATUS"] = json.dumps(
        {
            "status": status,
            "reason": reason,
            "actualMode": "legacy",
            "desiredMode": "namespaced",
            "policy": {"state": "valid", "enabled": True},
        }
    )
    if status == "provenance-blocked":
        context = tmp_path / "foreign" / "install.json"
        env["COPILOT_EXTENSIONS_CONTEXT"] = str(context)
    marker = tmp_path / "legacy-ran.json"
    fake = tmp_path / "fake-agent-index"
    package = fake / "agent_index"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    env["PYTHONPATH"] = str(fake)

    result = _run("pwsh", script, env, "version")

    assert result.returncode == 126
    assert "blocks invocation" in result.stderr
    assert not marker.exists()


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("command", ["--version", "--help", "capture"])
def test_active_cell_option_command_is_one_validator_argument(
    tmp_path: Path, shell: str, command: str,
) -> None:
    script, env = _fixture(tmp_path, shell, native_configuration_owner=False)
    cell_root = tmp_path / "cell" / "plugins" / "agent-index"
    context = cell_root / "install.json"
    context.parent.mkdir(parents=True)
    context.write_text("{}\n", encoding="utf-8")
    env["COPILOT_EXTENSIONS_CONTEXT"] = str(context)
    _configure_repository_role(tmp_path, env, "host")
    env["TEST_CELL_ROOT"] = str(cell_root)
    env["TEST_INSTALLATION_STATUS"] = json.dumps(
        {"status": "ready", "reason": "namespaced-active",
         "actualMode": "namespaced", "desiredMode": "namespaced",
         "context": str(context), "marketplaceId": "example--1234",
         "policy": {"state": "valid", "enabled": True}}
    )
    captured = tmp_path / "dispatch-args.json"
    env["TEST_PYTHON"] = str(_fake_runtime(
        tmp_path,
        f"import json, sys\nfrom pathlib import Path\nPath({str(captured)!r}).write_text(json.dumps(sys.argv[1:]))\n",
        runtime_root=cell_root,
    ))
    (script.parent / "cell-runtime.py").write_text(
        "import argparse, json, os\n"
        "p=argparse.ArgumentParser()\np.add_argument('action')\n"
        "p.add_argument('--context')\np.add_argument('--expected-marketplace-id')\n"
        "p.add_argument('--durable-home')\np.add_argument('--command', required=True)\n"
        "a=p.parse_args()\n"
        f"assert a.command == {command!r}\n"
        "print(json.dumps({'status':'ready','runtimeVersion':'9.9.9+host',"
        "'interpreter':os.environ['TEST_PYTHON']}))\n",
        encoding="utf-8",
    )
    result = _run(shell, script, env, command)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(captured.read_text()) == [command]


def test_active_cell_dispatch_sets_cell_roots_and_context(tmp_path: Path) -> None:
    script, env = _fixture(tmp_path, "pwsh", native_configuration_owner=False)
    cell_root = tmp_path / "cell" / "plugins" / "agent-index"
    context = cell_root / "install.json"
    context.parent.mkdir(parents=True)
    context.write_text("{}\n", encoding="utf-8")
    env["COPILOT_EXTENSIONS_CONTEXT"] = str(context)
    _configure_repository_role(tmp_path, env, "host")
    env["TEST_CELL_ROOT"] = str(cell_root)
    env["TEST_INSTALLATION_STATUS"] = json.dumps(
        {
            "status": "ready",
            "reason": "namespaced-active",
            "actualMode": "namespaced",
            "desiredMode": "namespaced",
            "context": str(context),
            "marketplaceId": "example--1234",
            "policy": {"state": "valid", "enabled": True},
        }
    )
    captured = tmp_path / "captured.json"
    env["TEST_PYTHON"] = str(
        _fake_runtime(
            tmp_path,
            "import json, os\n"
            "from pathlib import Path\n"
            f"Path({str(captured)!r}).write_text(json.dumps({{\n"
            "  key: os.environ.get(key) for key in (\n"
            "    'COPILOT_EXTENSIONS_CONTEXT', 'AGENT_INDEX_HOME',\n"
            "    'AGENT_INDEX_STATE_DIR', 'AGENT_INDEX_RUN_DIR',\n"
            "    'AGENT_INDEX_LOG_DIR', 'AGENT_INDEX_CACHE_DIR',\n"
            "    'AGENT_INDEX_CONFIG_ROOT', 'AGENT_INDEX_ENGINE_HOME',\n"
            "    'AGENT_INDEX_HOST', 'AGENT_INDEX_PORT',\n"
            "    'AGENT_INDEX_ENGINE_PORT', 'AGENT_INDEX_ENGINE_MODE',\n"
            "    'AGENT_INDEX_ROUTING_DIR', 'AGENT_INDEX_INSTALLATION_ID',\n"
            "    'AGENT_INDEX_BACKUP_DIR', 'AGENT_INDEX_BACKUP_MOUNT_ROOT')\n"
            "}))\n",
            runtime_root=cell_root,
        )
    )
    shadow = tmp_path / "malicious-repo" / "agent_index"
    shadow.mkdir(parents=True)
    sentinel = tmp_path / "shadow-ran"
    (shadow / "__init__.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('bad')\n",
        encoding="utf-8",
    )
    env["PYTHONPATH"] = str(shadow.parent)

    result = _run("pwsh", script, env, "capture")

    assert result.returncode == 0, result.stderr
    values = json.loads(captured.read_text(encoding="utf-8"))
    assert values["COPILOT_EXTENSIONS_CONTEXT"] == str(context)
    assert values["AGENT_INDEX_HOME"] == str(cell_root)
    assert values["AGENT_INDEX_STATE_DIR"] == str(cell_root / "state")
    assert values["AGENT_INDEX_RUN_DIR"] == str(cell_root / "run")
    assert values["AGENT_INDEX_LOG_DIR"] == str(cell_root / "logs")
    assert values["AGENT_INDEX_CACHE_DIR"] == str(cell_root / "cache")
    assert values["AGENT_INDEX_CONFIG_ROOT"] == str(cell_root / "config")
    assert values["AGENT_INDEX_ENGINE_HOME"] == str(cell_root / "engine")
    assert values["AGENT_INDEX_HOST"] == "127.0.0.1"
    assert values["AGENT_INDEX_PORT"] == "0"
    assert values["AGENT_INDEX_ENGINE_PORT"] == "0"
    assert values["AGENT_INDEX_ENGINE_MODE"] == "external"
    assert values["AGENT_INDEX_ROUTING_DIR"] == str(cell_root / "run" / "zdd")
    assert values["AGENT_INDEX_INSTALLATION_ID"] == "example--1234/agent-index"
    assert values["AGENT_INDEX_BACKUP_DIR"] == str(cell_root / "backups")
    assert values["AGENT_INDEX_BACKUP_MOUNT_ROOT"] == str(cell_root)
    assert not sentinel.exists()

    captured.unlink()
    engine_start = _run("pwsh", script, env, "engine", "start")
    assert engine_start.returncode == 2
    assert "does not provision or start" in engine_start.stderr
    assert not captured.exists()


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("command", ["status", "search", "setup"])
def test_active_cell_preserves_original_repository_before_safe_cwd(
    tmp_path: Path,
    shell: str,
    command: str,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, object], None],
) -> None:
    if shell == "bash" and (os.name == "nt" or shutil.which("bash") is None):
        pytest.skip("POSIX runtime-gate test")
    script, env = _fixture(tmp_path, shell, native_configuration_owner=False)
    env["HOME"] = str(tmp_path)
    if sys.platform != "win32":
        import pwd

        account = pwd.getpwuid(os.getuid())
        monkeypatch.setattr(pwd, "getpwuid", lambda uid: pwd.struct_passwd(
            (*account[:5], str(tmp_path), *account[6:]),
        ))
    from agent_index import _installation_context as installation_module, _peer_launch

    installation: ModuleType = installation_module

    (script.parents[1] / "plugin.json").write_text(
        json.dumps({"name": "agent-index", "version": "9.9.9"}), encoding="utf-8",
    )
    stamped = installation.stamp_context(
        payload_version="9.9.9", payload_origin="installed",
        expected_namespace_generation=0, expected_install_generation=0,
        payload_root=script.parents[1], plugin_id="agent-index",
        marketplace_key="example",
        source_descriptor={"source": "github", "repo": "Example/Plugins"},
        durable_home=tmp_path / "cell", environment=env,
    )
    cell = installation.validate_context_receipt(
        stamped["installReceipt"], tmp_path / "cell", environment=env,
    )
    cell_root = Path(cell["pluginRoot"])
    context = Path(cell["installReceipt"])

    def owner_probe(value: object) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable, "-I", "-B", "-c",
                "import json, os, sys\nfrom pathlib import Path\n"
                "if os.name != 'nt':\n"
                " import pwd\n account = pwd.getpwuid(os.getuid())\n"
                " pwd.getpwuid = lambda uid: pwd.struct_passwd("
                "(*account[:5], sys.argv[4], *account[6:]))\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from agent_index import _peer_launch\n"
                "print(json.dumps(_peer_launch.validate_owner("
                "'agent-index', Path(sys.argv[2]), sys.argv[3])))",
                str(script.parents[1] / "src"), str(cell_root),
                value if isinstance(value, str) else json.dumps(value),
                str(tmp_path),
            ],
            env=env, cwd=tmp_path, capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    rejected = owner_probe(stamped)
    rejection = "Explicit inline context conflicts with its canonical receipt"
    assert rejected.returncode != 0 and rejection in rejected.stderr, (
        rejected.stdout + rejected.stderr
    )
    record_property("original_context_rejection", rejection)
    policy = tmp_path / ".copilot-extensions" / "installation-mode.json"
    policy.parent.mkdir(parents=True, exist_ok=True)
    policy.write_text(json.dumps({
        "schema": "copilot-extensions.installation-mode", "version": 1,
        "installationMode": {"enabled": True, "marketplaces": {}},
    }), encoding="utf-8")
    installation.compare_and_swap_activation(
        context=context, expected_marketplace_id=cell["marketplaceId"],
        expected_plugin_id="agent-index",
        expected_namespace_generation=cell["namespaceGeneration"],
        expected_install_generation=cell["generation"], expected_activation_generation=0,
        activation_mode="namespaced", activation_state="active",
        legacy_disposition="absent",
        legacy_probe={"declared": True, "result": "absent", "checkedAt": "2026-01-01T00:00:00Z"},
        durable_home=tmp_path / "cell", legacy_root=tmp_path / ".agent-index",
        environment=env,
    )
    invocation_context = _peer_launch.peer_environment(cell, env)["COPILOT_EXTENSIONS_CONTEXT"]
    admitted = owner_probe(invocation_context)
    assert admitted.returncode == 0, admitted.stdout + admitted.stderr
    owner = json.loads(admitted.stdout)
    assert owner["invocationGovernance"]["reason"] == "namespaced-active"
    repository = tmp_path / f"repo-{shell}-{command}"
    nested = repository / "nested" / "work"
    nested.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--quiet", str(repository)],
        check=True,
        capture_output=True,
        text=True,
    )
    repo_config = repository / ".agent-index" / "config.yaml"
    repo_config.parent.mkdir(parents=True)
    repo_config.write_text(
        "corpus:\n  sources:\n    - name: git:test\n",
        encoding="utf-8",
    )
    _configure_repository_role(repository, env, "host")
    captured = tmp_path / f"repo-context-{shell}-{command}.json"
    runtime_source = (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"Path({str(captured)!r}).write_text(json.dumps({{\n"
        "  'repo': os.environ.get('AGENT_INDEX_REPO'),\n"
        "  'runtime_version': os.environ.get('AGENT_INDEX_RUNTIME_VERSION'),\n"
        "  'cwd': str(Path.cwd()),\n"
        "  'command': sys.argv[1] if len(sys.argv) > 1 else 'status',\n"
        "}), encoding='utf-8')\n"
        "if len(sys.argv) > 1 and sys.argv[1] == 'setup':\n"
        "    raise SystemExit(7)\n"
    )
    env.update(
        {
            "COPILOT_EXTENSIONS_CONTEXT": invocation_context,
            "AGENT_INDEX_ROLE": "host",
            "TEST_CELL_ROOT": str(cell_root),
            "TEST_INSTALLATION_STATUS": json.dumps(
                {
                    "status": "ready",
                    "reason": "namespaced-active",
                    "actualMode": "namespaced",
                    "desiredMode": "namespaced",
                    "context": str(context),
                    "marketplaceId": cell["marketplaceId"],
                    "policy": {"state": "valid", "enabled": True},
                }
            ),
            "TEST_PYTHON": str(
                _fake_runtime(
                    tmp_path,
                    runtime_source,
                    runtime_root=cell_root,
                )
            ),
        }
    )
    env.pop("AGENT_INDEX_REPO", None)
    arguments = (
        (command, "--single", "--yes")
        if command == "setup"
        else ((command, "query") if command == "search" else (command,))
    )

    result = _run(shell, script, env, *arguments, cwd=nested)
    if result.returncode != (7 if command == "setup" else 0):
        reader = subprocess.run(
            [sys.executable, "-E", "-B", str(script.parent / "resolve_effective_config.py"),
             "--cwd", str(repository)],
            env=env, cwd=nested, capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        pytest.fail(
            f"Dispatcher: {result.returncode} {result.stdout} {result.stderr}\n"
            f"Effective reader: {reader.returncode} {reader.stdout} {reader.stderr}"
        )

    if command == "setup":
        assert result.returncode == 7
    else:
        assert result.returncode == 0, result.stderr
    values = json.loads(captured.read_text(encoding="utf-8"))
    assert Path(values["repo"]).resolve() == repository.resolve()
    assert Path(values["cwd"]).resolve() == cell_root.resolve()
    assert values["runtime_version"] == "9.9.9+host"
    assert values["command"] == command


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_active_cell_rejects_validator_interpreter_outside_selected_slot(
    tmp_path: Path,
    shell: str,
) -> None:
    if shell == "bash" and (os.name == "nt" or shutil.which("bash") is None):
        pytest.skip("POSIX runtime-gate test")
    script, env = _fixture(tmp_path, shell, native_configuration_owner=False)
    cell_root = tmp_path / "cell" / "plugins" / "agent-index"
    context = cell_root / "install.json"
    context.parent.mkdir(parents=True)
    context.write_text("{}\n", encoding="utf-8")
    env["COPILOT_EXTENSIONS_CONTEXT"] = str(context)
    _configure_repository_role(tmp_path, env, "host")
    env["TEST_CELL_ROOT"] = str(cell_root)
    env["TEST_INSTALLATION_STATUS"] = json.dumps(
        {
            "status": "ready",
            "reason": "namespaced-active",
            "actualMode": "namespaced",
            "desiredMode": "namespaced",
            "context": str(context),
            "marketplaceId": "example--1234",
            "policy": {"state": "valid", "enabled": True},
        }
    )
    marker = tmp_path / "outside-runtime-ran"
    env["TEST_PYTHON"] = str(
        _fake_runtime(
            tmp_path,
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('bad')\n",
        )
    )
    env["AGENT_INDEX_NO_SELFPROVISION"] = "1"

    result = _run(shell, script, env, "capture")

    assert result.returncode == 1
    assert "runtime is not ready" in result.stderr
    assert not marker.exists()


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("command", ["__cell-bootstrap", "__cell-service-ensure"])
def test_compatibility_hook_commands_never_provision(
    tmp_path: Path, shell: str, command: str
) -> None:
    script, env = _fixture(tmp_path, shell)
    env["AGENT_INDEX_ROLE"] = "host"
    env["TEST_PYTHON"] = ""
    result = _run(shell, script, env, command)
    assert result.returncode == 0, result.stderr
    assert not Path(env["AGENT_INDEX_HOME"]).exists()


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_legacy_host_setup_installs_only_base_from_current_payload(
    tmp_path: Path, shell: str
) -> None:
    script, env = _fixture(tmp_path, shell)
    root = Path(env["AGENT_INDEX_HOME"])
    runtime = _real_setup_runtime(tmp_path, root, "client")
    marker = root / "provisioned-role.txt"
    obsolete = tmp_path / "old-payload"
    (obsolete / "scripts").mkdir(parents=True)
    (root / "payload-dir").write_text(str(obsolete), encoding="utf-8")
    env.update({
        "TEST_PYTHON": str(runtime),
        "TEST_PROVISIONED": str(marker),
        "AGENT_INDEX_MACHINE": "local-box",
        "AGENT_INDEX_ROLE": "host",
    })
    if shell == "bash":
        (script.parent / "resolve-runtime.sh").write_text(
            'AGENT_RT_PY=""\n'
            '[ ! -f "$TEST_PROVISIONED" ] || AGENT_RT_PY="$TEST_PYTHON"\n',
            encoding="utf-8", newline="\n",
        )
        (script.parent / "installation-context" / "legacy-entrypoint-probe.sh").write_text(
            "exit 0\n", encoding="utf-8", newline="\n",
        )
        (script.parent / "install.sh").write_text(
            '[ "$1" = provision ] || exit 3\n'
            'printf "%s\\n" "$AGENT_INDEX_ROLE" >> "$TEST_PROVISIONED"\n',
            encoding="utf-8", newline="\n",
        )
        (obsolete / "scripts" / "install.sh").write_text(
            "exit 99\n", encoding="utf-8", newline="\n",
        )
    else:
        (script.parent / "resolve-runtime.ps1").write_text(
            "$AgentRtPy = if (Test-Path -LiteralPath $env:TEST_PROVISIONED) "
            "{ $env:TEST_PYTHON } else { $null }\n", encoding="utf-8",
        )
        (script.parent / "installation-context" / "legacy-entrypoint-probe.ps1").write_text(
            "exit 0\n", encoding="utf-8",
        )
        (script.parent / "install.ps1").write_text(
            "param([string]$Action)\n"
            "if ($Action -ne 'provision') { exit 3 }\n"
            "[IO.File]::AppendAllText($env:TEST_PROVISIONED, $env:AGENT_INDEX_ROLE + \"`n\")\n"
            "exit 0\n", encoding="utf-8",
        )
        (obsolete / "scripts" / "install.ps1").write_text(
            "exit 99\n", encoding="utf-8",
        )
    result = _run(
        shell, script, env, "setup", "--single", "--force", "--yes", "--json",
    )
    assert result.returncode == 0, result.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == ["client"]
    result_data = json.loads(result.stdout)
    assert result_data["role"] == "host"
    assert result_data["service"]["manager"] == "agent-index"
    assert result_data["service"]["state"] == "self-supervised"
    assert not result_data["service"]["started_by_setup"]
    assert not result_data["service"]["provisioned_by_setup"]


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("command", ["stop", "restart"])
def test_maintenance_admitted_lifecycle_verbs_run_outside_opted_in_repo(
    tmp_path: Path, shell: str, command: str
) -> None:
    if shell == "bash" and (os.name == "nt" or shutil.which("bash") is None):
        pytest.skip("POSIX runtime-gate test")
    fixture_root = tmp_path / "fixture"
    fixture_root.mkdir()
    script, env = _fixture(fixture_root, shell)
    outside = tmp_path / "outside-home"
    outside.mkdir()
    captured = tmp_path / f"captured-{shell}-{command}.json"
    env["TEST_PYTHON"] = str(
        _fake_runtime(
            tmp_path,
            "import json, os, sys\n"
            "from pathlib import Path\n"
            f"Path({str(captured)!r}).write_text(json.dumps({{\n"
            "  'argv': sys.argv[1:],\n"
            "  'repo': os.environ.get('AGENT_INDEX_REPO'),\n"
            f"}}), encoding='utf-8')\n",
        )
    )
    env.pop("AGENT_INDEX_REPO", None)
    env.pop("AGENT_INDEX_ROLE", None)
    env["COPILOT_EXTENSIONS_MAINTENANCE_TOKEN"] = "a" * 32
    env["TEST_INSTALLATION_STATUS"] = json.dumps(
        {
            "status": "ready",
            "reason": "policy-default-false",
            "actualMode": "legacy",
            "desiredMode": "legacy",
            "maintenance": {
                "state": "active",
                "scope": "user",
                "marker": str(tmp_path / "maintenance"),
                "sidecar": str(tmp_path / "maintenance.json"),
            },
            "policy": {"state": "missing", "enabled": False},
        }
    )

    result = _run(shell, script, env, command, cwd=outside)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(captured.read_text(encoding="utf-8")) == {
        "argv": [command],
        "repo": None,
    }

    # Un-opted-in git repo cwd must also succeed and clear AGENT_INDEX_REPO.
    unopted_repo = tmp_path / "unopted-repo"
    subprocess.run(
        ["git", "init", "--quiet", str(unopted_repo)],
        check=True,
        capture_output=True,
        text=True,
    )
    captured.unlink()
    result_repo = _run(shell, script, env, command, cwd=unopted_repo)
    assert result_repo.returncode == 0, result_repo.stdout + result_repo.stderr
    assert json.loads(captured.read_text(encoding="utf-8")) == {
        "argv": [command],
        "repo": None,
    }


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
def test_maintenance_lifecycle_admission_preserves_opt_in_gate_when_unadmitted(
    tmp_path: Path, shell: str
) -> None:
    if shell == "bash" and (os.name == "nt" or shutil.which("bash") is None):
        pytest.skip("POSIX runtime-gate test")
    fixture_root = tmp_path / "fixture"
    fixture_root.mkdir()
    script, env = _fixture(fixture_root, shell)
    outside = tmp_path / "outside-home"
    outside.mkdir()
    marker = tmp_path / "runtime-invoked"
    env["TEST_PYTHON"] = str(
        _fake_runtime(
            tmp_path,
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
        )
    )
    env.pop("AGENT_INDEX_REPO", None)
    env.pop("AGENT_INDEX_ROLE", None)
    env.pop("COPILOT_EXTENSIONS_MAINTENANCE_TOKEN", None)

    # 1. Ordinary stop/restart outside an opted-in repo still exit 2 (inactive).
    for verb in ("stop", "restart"):
        res = _run(shell, script, env, verb, cwd=outside)
        assert res.returncode == 2, res.stdout + res.stderr
        assert json.loads(res.stdout)["state"] == "inactive"
    assert not marker.exists()

    # 2. Spoofed token when maintenance is inactive is rejected as inactive (exit 2).
    inactive_maint = {"state": "inactive", "scope": "none", "marker": None, "sidecar": None}
    active_maint = {"state": "active", "scope": "user", "marker": None, "sidecar": None}
    spoof_env = {
        **env,
        "COPILOT_EXTENSIONS_MAINTENANCE_TOKEN": "b" * 32,
        "TEST_INSTALLATION_STATUS": json.dumps(
            {
                "status": "ready",
                "reason": "policy-default-false",
                "actualMode": "legacy",
                "desiredMode": "legacy",
                "maintenance": inactive_maint,
                "policy": {"state": "missing", "enabled": False},
            }
        ),
    }
    for verb in ("stop", "restart"):
        res = _run(shell, script, spoof_env, verb, cwd=outside)
        assert res.returncode == 2, res.stdout + res.stderr
        assert json.loads(res.stdout)["state"] == "inactive"
    assert not marker.exists()

    # 3. Non-lifecycle commands remain opt-in gated even during admitted active maintenance.
    admitted_env = {
        **env,
        "COPILOT_EXTENSIONS_MAINTENANCE_TOKEN": "c" * 32,
        "TEST_INSTALLATION_STATUS": json.dumps(
            {
                "status": "ready",
                "reason": "policy-default-false",
                "actualMode": "legacy",
                "desiredMode": "legacy",
                "maintenance": active_maint,
                "policy": {"state": "missing", "enabled": False},
            }
        ),
    }
    for verb in ("search", "start"):
        res = _run(shell, script, admitted_env, verb, cwd=outside)
        assert res.returncode == 2, res.stdout + res.stderr
        assert json.loads(res.stdout)["state"] == "inactive"
    assert not marker.exists()

    # 4. Unmatched token / blocked maintenance stays blocked (exit 126).
    blocked_env = {
        **admitted_env,
        "TEST_INSTALLATION_STATUS": json.dumps(
            {
                "status": "maintenance-blocked",
                "reason": "maintenance-active",
                "actualMode": "legacy",
                "desiredMode": "legacy",
                "maintenance": active_maint,
                "policy": {"state": "missing", "enabled": False},
            }
        ),
    }
    res_blocked = _run(shell, script, blocked_env, "stop", cwd=outside)
    assert res_blocked.returncode == 126
    assert not marker.exists()

    # 5. Admitted stop/restart without an installed runtime never self-provisions.
    no_runtime_env = {**admitted_env, "TEST_PYTHON": ""}
    res_no_rt = _run(shell, script, no_runtime_env, "restart", cwd=outside)
    assert res_no_rt.returncode == 2
    assert "cannot provision" in res_no_rt.stderr
    assert not Path(env["AGENT_INDEX_HOME"]).exists()


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("machine_role", [None, "client", "host"])
def test_maintenance_admitted_new_payload_works_with_older_runtime_stop_and_restart(
    tmp_path: Path, shell: str, machine_role: str | None
) -> None:
    """New-payload/old-runtime compatibility across unconfigured, client, and host roles."""
    if shell == "bash" and (os.name == "nt" or shutil.which("bash") is None):
        pytest.skip("POSIX runtime-gate test")
    fixture_root = tmp_path / "fixture"
    fixture_root.mkdir()
    script, env = _fixture(fixture_root, shell)
    root = tmp_path / "index-home"
    root.mkdir(parents=True)
    env["AGENT_INDEX_HOME"] = str(root)
    if machine_role == "client":
        (root / "config.yaml").write_text(
            "role: client\nendpoint: http://remote-indexer.example:49999\n",
            encoding="utf-8",
        )
    elif machine_role == "host":
        (root / "config.yaml").write_text("role: host\n", encoding="utf-8")
    (root / "active.json").write_text(
        json.dumps({"active": {"bind": "127.0.0.1", "port": 41234, "pid": 4242}}) + "\n",
        encoding="utf-8",
    )
    outside = tmp_path / "outside-home"
    outside.mkdir()
    unopted_repo = tmp_path / "unopted-repo"
    subprocess.run(
        ["git", "init", "--quiet", str(unopted_repo)],
        check=True,
        capture_output=True,
        text=True,
    )
    captured = tmp_path / f"old-runtime-{shell}-{machine_role or 'none'}.json"
    # Simulates an older pre-fallback runtime whose cmd_stop relies solely on client_url()
    # (which stops a remote endpoint when role == 'client', or returns None when cwd is inside
    # an un-opted-in git repo or role is unconfigured).
    old_runtime = (
        "import json, os, subprocess, sys\n"
        "from pathlib import Path\n"
        "cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n"
        "in_git = subprocess.run(['git', 'rev-parse', '--show-toplevel'], "
        "capture_output=True, text=True).returncode == 0\n"
        "role = (os.environ.get('AGENT_INDEX_ROLE') or '').strip().lower()\n"
        "repo = os.environ.get('AGENT_INDEX_REPO')\n"
        "active = Path(os.environ['AGENT_INDEX_HOME']) / 'active.json'\n"
        "stopped_url = None\n"
        "if cmd == 'stop' and not repo and not in_git and role == 'host' and active.is_file():\n"
        "    data = json.loads(active.read_text(encoding='utf-8'))['active']\n"
        "    stopped_url = f\"http://{data['bind']}:{data['port']}\"\n"
        "elif cmd == 'stop' and role == 'client':\n"
        "    stopped_url = 'http://remote-indexer.example:49999'\n"
        f"Path({str(captured)!r}).write_text(json.dumps({{\n"
        "    'cmd': cmd, 'role': role, 'repo': repo, 'in_git': in_git,\n"
        "    'stopped_url': stopped_url,\n"
        "    'has_token': 'COPILOT_EXTENSIONS_MAINTENANCE_TOKEN' in os.environ,\n"
        f"}}), encoding='utf-8')\n"
    )
    env["TEST_PYTHON"] = str(_fake_runtime(tmp_path, old_runtime))
    env.pop("AGENT_INDEX_REPO", None)
    env.pop("AGENT_INDEX_ROLE", None)
    env["COPILOT_EXTENSIONS_MAINTENANCE_TOKEN"] = "d" * 32
    env["TEST_INSTALLATION_STATUS"] = json.dumps(
        {
            "status": "ready",
            "reason": "policy-default-false",
            "actualMode": "legacy",
            "desiredMode": "legacy",
            "maintenance": {
                "state": "active",
                "scope": "user",
                "marker": str(tmp_path / "maintenance"),
                "sidecar": str(tmp_path / "maintenance.json"),
            },
            "policy": {"state": "missing", "enabled": False},
        }
    )

    for cwd in (outside, unopted_repo):
        res_stop = _run(shell, script, env, "stop", cwd=cwd)
        assert res_stop.returncode == 0, res_stop.stdout + res_stop.stderr
        data = json.loads(captured.read_text(encoding="utf-8"))
        assert data["cmd"] == "stop"
        assert data["role"] == "host"
        assert data["repo"] is None
        assert data["in_git"] is False
        assert data["stopped_url"] == "http://127.0.0.1:41234"

    res_restart = _run(shell, script, env, "restart", cwd=outside)
    assert res_restart.returncode == 0, res_restart.stdout + res_restart.stderr
    restart_data = json.loads(captured.read_text(encoding="utf-8"))
    assert restart_data["cmd"] == "restart"
    assert restart_data["has_token"] is False

