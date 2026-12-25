"""Standalone early setup uses managed Python without ambient interpreter fallback."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[3]
_path = ROOT / "plugins/agent-codespaces/tests/native_uninstall/test_external_uninstall_interpreter.py"
_spec = importlib.util.spec_from_file_location("_codespaces_seed_support", _path)
assert _spec is not None and _spec.loader is not None
support = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = support
_spec.loader.exec_module(support)
prepared_uninstall_python = support.prepared_uninstall_python
pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]


@dataclass
class Seed:
    scripts: Path
    root: Path
    support: Path
    tools: Path
    uv: Path
    python: Path
    env: dict[str, str]
    log: Path


def _quote(value: object, shell: str) -> str:
    text = str(value)
    return "'" + text.replace("'", "'\\''" if shell == "bash" else "''") + "'"


@pytest.fixture
def seed(
    tmp_path: Path, materialized: bool, shell: str,
    prepared_uninstall_python: tuple[Path, Path, Path],
    request: pytest.FixtureRequest,
) -> Seed:
    support._host(shell)
    uv, python, store = prepared_uninstall_python
    plugin = getattr(request, "param", "agent-codespaces")
    payload, root, internal, _ = support._case(
        tmp_path, plugin, ".venv", provisioned=False,
        prepare_uninstall_profile=plugin != "agent-bridge",
    )
    root.chmod(0o700)
    scripts = payload / "scripts"
    # Keep the actual raw partial-provider shape and its canonical engine reference.
    helper_root = support._prepared_payload(payload, materialized, shell)
    if payload.name == "agent-mcp" and not materialized:
        for name in ("bootstrap-uv.sh", "bootstrap-uv.ps1"):
            (scripts / name).unlink()
    tools = support._path_bin(tmp_path / "private tools", None)
    shutil.copy2(uv, tools / uv.name)
    for name in ("sh", "cp"):
        if os.name != "nt":
            executable = shutil.which(name)
            assert executable
            (tools / name).symlink_to(executable)
    for name in ("python", "python3", "py"):
        poison = tools / (name + ".cmd" if os.name == "nt" else name)
        poison.write_text(
            '@echo off\n> "%AMBIENT_MARKER%" echo called\nexit /b 91\n' if os.name == "nt" else
            '#!/bin/sh\nprintf called > "$AMBIENT_MARKER"\nexit 91\n', encoding="utf-8",
        )
        poison.chmod(0o700)
    log = tmp_path / "uv-calls"
    env = support._environment(root.parent, [tools])
    for name in ("UV_INSTALL_DIR", "UV_UNMANAGED_INSTALL", "XDG_BIN_HOME", "XDG_DATA_HOME"):
        env.pop(name, None)
    env.update(
        UV_PYTHON_INSTALL_DIR=str(store), UV_CACHE_DIR=str(tmp_path / "uv-cache"),
        UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never",
        UV_PYTHON="unrelated-python", UV_NO_MANAGED_PYTHON="1",
        UV_CONFIG_FILE="missing-relative.toml", VIRTUAL_ENV=str(internal),
        PYTHONHOME="unrelated", PYTHONPATH="unrelated",
        AMBIENT_MARKER=str(tmp_path / "ambient-ran"), CODESPACES_UNINSTALL_UV_LOG=str(log),
        COPILOT_EXT_NO_FLOCK="1", COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC="2",
    )
    if os.name == "nt" and payload.name == "agent-pull-requests":
        # Governance has its own existing setup binding, before the helper under test.
        env["COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON"] = str(python)
    return Seed(scripts, root, helper_root, tools, tools / uv.name, python, env, log)


def _run(seed: Seed, shell: str, operation: str) -> subprocess.CompletedProcess[str]:
    probe = (
        "import json,sys; print(json.dumps({'python':sys.executable,"
        "'version':list(sys.version_info[:3]),'stdin':sys.stdin.read(),"
        "'isolated':sys.flags.isolated,'bytecode':sys.dont_write_bytecode,"
        "'runtime_version':'1.0.0'}))"
    )
    plugin = json.loads((seed.scripts.parent / "plugin.json").read_text())["name"]
    pull_requests = plugin == "agent-pull-requests"
    ssh = plugin == "agent-ssh"
    bridge = plugin == "agent-bridge"
    source_identity = pull_requests or ssh or bridge
    stem = "pull_requests" if pull_requests else "ssh" if ssh else "bridge" if bridge else "codespaces"
    title = "PullRequests" if pull_requests else "Ssh" if ssh else "Bridge" if bridge else "Codespaces"
    target = "versioned_runtime_source.py" if source_identity else "versioned_runtime.py"
    (seed.scripts / target).write_text(probe, encoding="utf-8")
    installer = seed.scripts / ("install.sh" if shell == "bash" else "install.ps1")
    expression = (
        r"^_initialize_source_runtime\(\) \{.*?^\}" if bridge and shell == "bash" else
        r"^_source_runtime_identity\(\) \{.*?^\}" if source_identity and shell == "bash" else
        r"^function Get-SourceRuntimeIdentity \{.*?^\}" if source_identity else
        r"^_run_versioned_runtime\(\) \{.*?^\}" if shell == "bash" else
        r"^function Invoke-VersionedRuntime \{.*?^\}"
    )
    helper = re.search(expression, installer.read_text(), re.M | re.S)
    assert helper is not None
    source_python = ""
    if ssh and shell == "bash":
        selector = re.search(r"^_source_python\(\) \{.*?^\}", installer.read_text(), re.M | re.S)
        assert selector is not None
        source_python = selector.group()
    if shell == "bash":
        code = (
            f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
            f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
            f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\nPACKAGE_VERSION=1.0.0\n"
            + (f"INSTALL_DIR={_quote(seed.root, shell)}\nexport COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN=fixture\n" if bridge else "")
            +
            f"{support._bootstrap(seed.scripts.parent, shell)}\n{source_python}\n{helper.group()}\n"
            f"_initialize_{stem}_bootstrap {operation} || exit $?\n"
            + ('_initialize_source_runtime || exit $?\nprintf "%s\\n" "$SOURCE_RUNTIME_IDENTITY"\n' if bridge else
               "_source_runtime_identity\n" if source_identity else "_run_versioned_runtime --fixture\n")
        )
        command = [support._host(shell), "--noprofile", "--norc", "-c", code]
    else:
        code = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
            f"$WheelProfile=''\n$Action='install'\n$script:{title}InstallerSelection=$null\n"
            + (f"$driverPython=$null\n$InstallDir={_quote(seed.root, shell)}\n"
               f"$ScriptDir={_quote(seed.scripts, shell)}\n" if bridge else "")
            +
            f"$PluginDir={_quote(seed.scripts.parent, shell)}\n$PackageVersion='1.0.0'\n"
            f"{support._bootstrap(seed.scripts.parent, shell)}\n{helper.group()}\n"
            f"Initialize-{title}Bootstrap -Operation {operation}\n"
            + ("Get-SourceRuntimeIdentity\n" if source_identity else
               "$result=Invoke-VersionedRuntime -Arguments @('--fixture')\n"
               "$result.Output\nexit $result.ExitCode\n")
        )
        harness = seed.scripts / "seed-probe.ps1"
        harness.write_text(code, encoding="utf-8")
        command = [support._host(shell), "-NoProfile", "-File", str(harness)]
    return subprocess.run(
        command, input="caller input\n", capture_output=True, text=True,
        env=seed.env, cwd=seed.root.parent, timeout=40, creationflags=support.FLAGS,
    )


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-codespaces", "agent-pull-requests", "agent-ssh", "agent-bridge"), indirect=True)
@pytest.mark.parametrize(
    "mode", ("Prepare", "Inspect", "missing-uv", "missing-request", "unprepared",
             "cold-uv", "source-install", "source-stamp", "status"),
)
def test_codespaces_installer_seed(
    seed: Seed, shell: str, materialized: bool, mode: str,
    record_property: Callable[[str, object], None],
) -> None:
    if mode in ("missing-uv", "cold-uv", "status"):
        hidden = seed.uv.with_name("unavailable-" + seed.uv.name)
        seed.uv.rename(hidden)
        seed.env["SEED_TEST_UV"] = str(hidden)
    if mode == "missing-request":
        (seed.support / "installer-instance-python-version.txt").unlink()
    if mode == "unprepared":
        store = seed.root.parent / "empty-store"
        store.mkdir()
        seed.env["UV_PYTHON_INSTALL_DIR"] = str(store)
    bridge_cold = mode == "cold-uv" and seed.scripts.parent.name == "agent-bridge"
    if bridge_cold:
        seed.env["UV_INSTALL_DIR"] = str(seed.root.parent / "user tools")
        seed.env["SEED_UV_OWNER"] = str(seed.root.parent / "uv-owner")
    if mode == "cold-uv" and not bridge_cold:
        destination = seed.root.parent / "user tools"
        seed.env["UV_INSTALL_DIR"] = str(destination)
        if shell == "bash":
            downloader = seed.tools / "curl"
            downloader.write_text(
                "#!/bin/sh\ncat <<'INERT_INSTALLER'\n"
                'mkdir -p "$UV_INSTALL_DIR"\n'
                'cp "$SEED_TEST_UV" "$UV_INSTALL_DIR/uv"\n'
                'chmod +x "$UV_INSTALL_DIR/uv"\n'
                "INERT_INSTALLER\n", encoding="utf-8",
            )
            downloader.chmod(0o700)
        else:
            entry = seed.scripts / "installer-bootstrap.ps1"
            text = entry.read_text()
            entry.write_text(text[:text.index("if ($PrepareUv) {")] + (
                "if ($PrepareUv) {\n"
                " [void][IO.Directory]::CreateDirectory($env:UV_INSTALL_DIR)\n"
                " [IO.File]::Copy($env:SEED_TEST_UV,"
                f" (Join-Path $env:UV_INSTALL_DIR '{seed.uv.name}'))\nexit 0\n}}\n"
            ), encoding="utf-8")
    before = {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    samples = []
    for _ in range(2 if mode in ("Prepare", "Inspect") else 1):
        started = time.monotonic()
        if mode in (
            "source-install", "source-stamp", "source-status", "source-start", "source-stop", "status",
        ) or bridge_cold:
            proof = seed.root.parent / "source-proof.json"
            seed.env["SEED_SOURCE_PROOF"] = str(proof)
            (seed.scripts / "versioned_runtime_source.py").write_text(
                "import json,os,sys\nfrom pathlib import Path\n"
                "target=Path(os.environ['SEED_SOURCE_PROOF'])\n"
                "calls=json.loads(target.read_text())['calls'] if target.exists() else 0\n"
                "target.write_text(json.dumps({'calls':calls+1,"
                "'python':sys.executable,'isolated':sys.flags.isolated,"
                "'bytecode':sys.dont_write_bytecode}),encoding='utf-8')\n"
                "print(json.dumps({'runtime_version':'1.0.0'}))\n", encoding="utf-8",
            )
            seed.env.update(
                COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN="fixture",
                COPILOT_EXTENSIONS_RUNTIME_SOURCE_TARGET="fixture",
            )
            action = "install" if bridge_cold else mode.removeprefix("source-")
            entry = seed.scripts / ("install.sh" if shell == "bash" else "install.ps1")
            text = entry.read_text()
            if bridge_cold:
                owner = (
                    '_ensure_uv() {\nmkdir -p "$UV_INSTALL_DIR"\n'
                    'cp "$SEED_TEST_UV" "$UV_INSTALL_DIR/uv"\nchmod +x "$UV_INSTALL_DIR/uv"\n'
                    'export PATH="$UV_INSTALL_DIR:$PATH"\nprintf owner >> "$SEED_UV_OWNER"\n}'
                    if shell == "bash" else
                    "function Ensure-Uv {\n[void][IO.Directory]::CreateDirectory($env:UV_INSTALL_DIR)\n"
                    f"[IO.File]::Copy($env:SEED_TEST_UV,(Join-Path $env:UV_INSTALL_DIR '{seed.uv.name}'))\n"
                    "$env:PATH=$env:UV_INSTALL_DIR+[IO.Path]::PathSeparator+$env:PATH\n"
                    "[IO.File]::AppendAllText($env:SEED_UV_OWNER,'owner')\nreturn $true\n}"
                )
                pattern = r"^_ensure_uv\(\) \{.*?^\}" if shell == "bash" else r"^function Ensure-Uv \{.*?^\}"
                text, count = re.subn(pattern, lambda _: owner, text, flags=re.M | re.S)
                assert count == 1
            marker = (
                "_initialize_source_runtime || exit 1\n"
                if shell == "bash" and seed.scripts.parent.name in ("agent-ssh", "agent-bridge") else
                "    if ($Action -ne 'schedule' -and -not $ForceTaskRepair) { Initialize-SourceRuntime }\n"
                if shell != "bash" and seed.scripts.parent.name == "agent-bridge" else
                "Initialize-SourceRuntime\n"
                if shell != "bash" and seed.scripts.parent.name == "agent-ssh" else
                "    _initialize_source_runtime || exit 1\n"
                if shell == "bash" and seed.scripts.parent.name == "agent-pull-requests" else
                "if ($Action -in @('install', 'update', 'stamp', 'provision')) { Initialize-SourceRuntime }\n"
                if seed.scripts.parent.name == "agent-pull-requests" else
                "        _initialize_source_runtime || exit 1\n" if shell == "bash" else
                "        Initialize-SourceRuntime\n"
            )
            assert text.count(marker) == 1
            replacement = (
                marker.replace("Initialize-SourceRuntime }", "Initialize-SourceRuntime; exit 0 }")
                if shell != "bash" and seed.scripts.parent.name == "agent-pull-requests" else
                marker + "        exit 0\n"
            )
            if seed.scripts.parent.name == "agent-ssh":
                replacement = marker + (
                    "_assert_source_runtime_identity || exit 1\n" * 2 + "exit 0\n"
                    if shell == "bash" else "Assert-SourceRuntimeIdentity\n" * 2 + "exit 0\n"
                )
            entry.write_text(text.replace(marker, replacement), encoding="utf-8")
            command = (
                [support._host(shell), str(entry), action, "--install-dir", str(seed.root)]
                if shell == "bash" else
                [support._host(shell), "-NoProfile", "-File", str(entry),
                 "-Action", action, "-InstallDir", str(seed.root)]
            )
            result = subprocess.run(
                command, capture_output=True, text=True, env=seed.env,
                cwd=seed.root.parent, timeout=40, creationflags=support.FLAGS,
            )
        else:
            operation = "Prepare" if mode in ("Prepare", "cold-uv") else "Inspect"
            result = _run(seed, shell, operation)
        samples.append(time.monotonic() - started)
        success = mode not in ("missing-uv", "missing-request", "unprepared", "status")
        if mode == "status":
            if seed.scripts.parent.name in ("agent-ssh", "agent-bridge"):
                # Source-receipt validation on status never acquires prerequisites.
                assert result.returncode != 0, result.stdout + result.stderr
            else:
                expected = "agent-pull-requests status" if seed.scripts.parent.name == "agent-pull-requests" else "Agent Codespaces Status"
                assert expected in result.stdout, result.stdout + result.stderr
        else:
            assert (result.returncode == 0) == success, result.stdout + result.stderr
        assert not Path(seed.env["AMBIENT_MARKER"]).exists()
        if mode in ("Prepare", "Inspect", "cold-uv") and not bridge_cold:
            observed = json.loads(result.stdout)
            assert Path(observed["python"]).resolve() == seed.python
            assert observed["version"] == [3, 12, 16]
            assert observed["stdin"] == "caller input\n"
            assert observed["isolated"] == 1 and observed["bytecode"]
        elif mode.startswith("source-") or bridge_cold:
            observed = json.loads(proof.read_text())
            assert Path(observed["python"]).resolve() == seed.python
            assert observed["isolated"] == 1 and observed["bytecode"]
            if seed.scripts.parent.name == "agent-ssh":
                assert observed["calls"] == 3
            elif seed.scripts.parent.name == "agent-bridge":
                assert observed["calls"] == 1
            if bridge_cold:
                assert Path(seed.env["SEED_UV_OWNER"]).read_text() == "owner"
        elif mode == "status":
            assert not proof.exists()
        if not success or mode == "status":
            assert {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()} == before
    calls = seed.log.read_text().splitlines() if seed.log.exists() else []
    assert not any(" pip " in call or " run " in call for call in calls)
    if mode not in ("Prepare", "cold-uv", "source-install"):
        assert not any("python install" in call for call in calls)
    if mode == "status":
        assert not calls
    elif mode in (
        "Prepare", "Inspect", "cold-uv", "source-install", "source-stamp", "source-status",
        "source-start", "source-stop",
    ):
        assert any(
            "python find --no-project --system --managed-python --no-python-downloads cpython@3.12.16"
            in call for call in calls
        )
    if seed.scripts.parent.name in ("agent-ssh", "agent-bridge") and (mode.startswith("source-") or bridge_cold):
        assert sum("python find" in call for call in calls) == 1, calls
    record_property("codespaces_installer_seed", json.dumps({
        "plugin": seed.scripts.parent.name,
        "shell": shell, "materialized": materialized, "mode": mode,
        "network": "disabled", "bootstrap_python": "3.12.16", "ambient_calls": 0,
        "uv_calls": calls, "samples_seconds": samples,
    }, sort_keys=True))


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-ssh",), indirect=True)
def test_ssh_source_status_reuses_bootstrap(
    seed: Seed, shell: str, materialized: bool,
    record_property: Callable[[str, object], None],
) -> None:
    test_codespaces_installer_seed(seed, shell, materialized, "source-status", record_property)


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
def test_bridge_source_status_reuses_bootstrap(
    seed: Seed, shell: str, materialized: bool,
    record_property: Callable[[str, object], None],
) -> None:
    test_codespaces_installer_seed(seed, shell, materialized, "source-status", record_property)


@pytest.mark.parametrize("shell", tuple(host for host in support.HOSTS if host.values[0] == "bash"))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("action", ("start", "stop"))
@pytest.mark.parametrize("qualified", (False, True), ids=("optional", "source"))
def test_bridge_lifecycle_reuses_parent_bootstrap(
    seed: Seed, shell: str, materialized: bool, action: str, qualified: bool,
    record_property: Callable[[str, object], None],
) -> None:
    if qualified:
        test_codespaces_installer_seed(
            seed, shell, materialized, "source-" + action, record_property,
        )
    else:
        seed.uv.rename(seed.uv.with_name("unavailable-" + seed.uv.name))
        assert "COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN" not in seed.env
        assert not (seed.scripts.parent / "runtime-source.json").exists()
        entry = seed.scripts / "install.sh"
        marker = "_initialize_source_runtime || exit 1\n"
        text = entry.read_text()
        assert text.count(marker) == 1
        entry.write_text(text.replace(marker, marker + "exit 0\n"), encoding="utf-8")
        before = {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
        result = subprocess.run(
            [support._host(shell), str(entry), action, "--install-dir", str(seed.root)],
            capture_output=True, text=True, env=seed.env, cwd=seed.root.parent,
            timeout=40, creationflags=support.FLAGS,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()} == before
        assert not seed.log.exists()
        assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("bridge_lifecycle_bootstrap", json.dumps({
        "shell": shell, "materialized": materialized, "action": action, "qualified": qualified,
        "network": "disabled", "acquisitions": 0, "ambient_calls": 0,
        "uv_lookups": 1 if qualified else 0,
    }))


@pytest.mark.parametrize("shell", tuple(host for host in support.HOSTS if host.values[0] == "bash"))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("action", ("stamp", "status"))
@pytest.mark.parametrize(("root_name", "uv_location"), (
    *((root, location) for root in (
        "custom bridge root", "custom\nbridge root", "custom bridge root\n",
    ) for location in ("cache", "path")),
    pytest.param("custom:bridge root", "cache", id="colon-cache"),
))
def test_bridge_cached_uv_follows_explicit_root(
    seed: Seed, shell: str, materialized: bool, action: str, root_name: str, uv_location: str,
    record_property: Callable[[str, object], None],
) -> None:
    root = seed.root.with_name(root_name)
    seed.root.rename(root)
    cached = root / ("tool" if uv_location == "cache" else "path tools") / seed.uv.name
    cached.parent.mkdir()
    seed.uv.rename(cached)
    environment = {key: value for key, value in seed.env.items() if key != "INSTALL_DIR"}
    if uv_location == "path":
        environment["PATH"] = str(cached.parent) + os.pathsep + environment["PATH"]
    test_codespaces_installer_seed(
        replace(seed, root=root, uv=cached, env=environment), shell, materialized,
        "source-" + action, record_property,
    )
    record_property("bridge_cached_uv_root", json.dumps({
        "shell": shell, "materialized": materialized, "action": action,
        "root_name": root_name, "uv_location": uv_location,
        "network": "disabled", "acquisitions": 0, "ambient_calls": 0,
    }))


@pytest.mark.parametrize("shell", tuple(host for host in support.HOSTS if host.values[0] != "bash"))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
def test_bridge_stamp_retains_bootstrap_after_checkout_removal(
    seed: Seed, shell: str, materialized: bool,
    record_property: Callable[[str, object], None],
) -> None:
    source = seed.scripts.parents[2]
    if not materialized:
        reader = source / "plugins/agent-index/scripts"
        reader.mkdir(parents=True, exist_ok=True)
        for name in ("resolve_effective_config.py", "config_schema.py", "config_yaml.py"):
            shutil.move(seed.scripts / name, reader / name)
    capture = source / "libs/agent-procutil/src/agent_procutil"
    capture.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "libs/agent-procutil/src/agent_procutil/native_owned.sh", capture)
    project = tomllib.loads((seed.scripts.parent / "pyproject.toml").read_text())
    for name, declaration in project["tool"]["uv"]["sources"].items():
        library = (seed.scripts.parent / declaration["path"]).resolve()
        library.relative_to(source)
        library.mkdir(parents=True, exist_ok=True)
        (library / "pyproject.toml").write_text(
            f'[project]\nname="{name}"\nversion="1.0.0"\n', encoding="utf-8",
        )
    entry = seed.scripts / "install.ps1"
    text, count = re.subn(
        r"^function Write-Binstubs \{.*?(?=^function Resolve-SnapshotInstallerEngineSource \{)",
        "function Write-Binstubs {}\n\n",
        entry.read_text(), flags=re.M | re.S,
    )
    assert count == 1
    entry.write_text(text, encoding="utf-8")
    before = {p.relative_to(seed.root): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    started = time.monotonic()
    result = subprocess.run(
        [support._host(shell), "-NoProfile", "-File", str(entry),
         "-Action", "stamp", "-InstallDir", str(seed.root)],
        capture_output=True, text=True, env=seed.env, cwd=seed.root.parent,
        timeout=40, creationflags=support.FLAGS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot = Path((seed.root / "payload-dir").read_text().strip())
    assert snapshot.parent == seed.root / "snapshots"
    for name in (
        "installer-bootstrap.sh", "installer-bootstrap.ps1", "bootstrap-uv.sh", "bootstrap-uv.ps1",
        "installer-instance-python-version.txt", "bootstrap-capture.ps1", "bootstrap-capture.exe",
        "native_owned.sh", "native_capture.sh",
        "installer_pip_index.py",
        "resolve_effective_config.py", "config_schema.py", "config_yaml.py",
    ):
        assert (snapshot / "scripts" / name).is_file(), name
    source.rename(source.with_name("unavailable-source"))
    observed = _run(replace(seed, scripts=snapshot / "scripts"), shell, "Inspect")
    assert observed.returncode == 0, observed.stdout + observed.stderr
    assert Path(json.loads(observed.stdout)["python"]).resolve() == seed.python
    from test_ssh_installer_registry import _program

    registry_checkout = seed.root.parent / "registered checkout"
    library = registry_checkout / "libs" / "fixture'lib"
    library.mkdir(parents=True)
    (library / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    (Path(seed.env["HOME"]) / ".git-repos").write_text(
        "repos:\n  copilot-extensions:\n    path: " + json.dumps(str(registry_checkout)) + "\n",
        encoding="utf-8",
    )
    registry_probe = snapshot / "scripts/registry-probe.ps1"
    registry_probe.write_text(
        _program(replace(seed, scripts=snapshot / "scripts"), shell, "fixture'lib"),
        encoding="utf-8",
    )
    registry_result = subprocess.run(
        [support._host(shell), "-NoProfile", "-File", str(registry_probe)],
        capture_output=True, text=True, encoding="utf-8", env=seed.env,
        cwd=seed.root.parent, timeout=40, creationflags=support.FLAGS,
    )
    assert registry_result.returncode == 0, registry_result.stdout + registry_result.stderr
    assert Path(registry_result.stdout.strip()).samefile(library)
    from test_bridge_installer_feed import feed_program
    detached_seed = replace(seed, scripts=snapshot / "scripts", support=snapshot / "scripts")
    feed_probe = snapshot / "scripts/feed-probe.ps1"
    feed_probe.write_text(feed_program(detached_seed, shell, False), encoding="utf-8")
    feed_env = {
        key: value for key, value in seed.env.items()
        if not key.startswith("PIP_") and key not in ("UV_CONFIG_FILE", "UV_INDEX_URL", "UV_DEFAULT_INDEX")
    }
    feed_proof = seed.root.parent / "snapshot-feed.txt"
    feed_cwd = seed.root.parent / "snapshot-feed-cwd.txt"
    feed_env.update(
        PIP_INDEX_URL="https://snapshot.example.invalid/simple",
        FEED_INSTALL_PROOF=str(feed_proof), FEED_INSTALL_CWD=str(feed_cwd),
    )
    feed_result = subprocess.run(
        [support._host(shell), "-NoProfile", "-File", str(feed_probe)],
        capture_output=True, text=True, encoding="utf-8", env=feed_env,
        cwd=seed.root.parent, timeout=40, creationflags=support.FLAGS,
    )
    assert feed_result.returncode == 0, feed_result.stdout + feed_result.stderr
    assert feed_result.stdout.strip() == "https://snapshot.example.invalid/simple"
    assert "snapshot.example.invalid" in feed_proof.read_text()
    assert Path(feed_cwd.read_text()).samefile(seed.root.parent)
    assert all((seed.root / name).read_bytes() == value for name, value in before.items())
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("codespaces_installer_seed", json.dumps({
        "plugin": "agent-bridge", "shell": shell, "materialized": materialized, "mode": "snapshot",
        "network": "disabled", "bootstrap_python": "3.12.16", "ambient_calls": 0,
        "samples_seconds": [time.monotonic() - started],
    }))


@pytest.mark.parametrize("shell", tuple(host for host in support.HOSTS if host.values[0] != "bash"))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("binding", ("wheel", "driver"))
def test_bridge_bound_bootstrap_keeps_the_existing_owner(
    seed: Seed, shell: str, materialized: bool, binding: str,
    record_property: Callable[[str, object], None],
) -> None:
    seed.uv.rename(seed.uv.with_name("unavailable-" + seed.uv.name))
    code = (
        "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
        + ("$WheelProfile='fixture'\n" if binding == "wheel" else "$WheelProfile=''\n")
        + f"$WheelPython={_quote(seed.python, shell)}\n"
        + (f"$driverPython={_quote(seed.python, shell)}\n" if binding == "driver" else "$driverPython=$null\n")
        + "$script:BridgeInstallerSelection=$null\n"
        + f"$env:COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON={_quote(seed.tools / 'python3.cmd', shell)}\n"
        + support._bootstrap(seed.scripts.parent, shell) + "\n"
        + f"if ((Get-BootstrapPython) -cne {_quote(seed.python, shell)}) {{ throw 'Bootstrap owner changed' }}\n"
    )
    script = seed.scripts / "bound-bootstrap.ps1"
    script.write_text(code, encoding="utf-8")
    result = subprocess.run(
        [support._host(shell), "-NoProfile", "-File", str(script)],
        capture_output=True, text=True, env=seed.env, cwd=seed.root.parent,
        timeout=40, creationflags=support.FLAGS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert not seed.log.exists()
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("bridge_bound_bootstrap", json.dumps({
        "shell": shell, "materialized": materialized, "binding": binding,
        "network": "disabled", "uv_calls": 0, "ambient_calls": 0,
    }))


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-ssh",), indirect=True)
def test_ssh_stamp_retains_bootstrap_after_checkout_removal(
    seed: Seed, shell: str, materialized: bool,
    record_property: Callable[[str, object], None],
) -> None:
    source = seed.scripts.parents[2]
    capture = source / "libs/agent-procutil/src/agent_procutil"
    capture.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "libs/agent-procutil/src/agent_procutil/native_owned.sh", capture)
    for name in (
        "agent-procutil", "dropin-registry", "ssh-manager", "venue-copilot", "zdd",
        "remote-login-shell", "fleet-contracts", "machine-transport", "plugin-resolve",
        "update-driver", "single-instance-lease", "configuration-layers", "cli-core", "killswitch",
    ):
        library = source / "libs" / name
        library.mkdir(parents=True, exist_ok=True)
        (library / "pyproject.toml").write_text(
            f'[project]\nname="{name}"\nversion="1.0.0"\n', encoding="utf-8",
        )
    # Keep real stamp copying, materializers and publication; isolate binstub enrollment.
    suffix = "sh" if shell == "bash" else "ps1"
    entry = seed.scripts / ("install." + suffix)
    text = entry.read_text()
    pattern = r"^_deploy_binstub\(\) \{.*?^\}" if shell == "bash" else r"^function Write-Binstubs \{.*?^\}"
    text, count = re.subn(
        pattern, "_deploy_binstub() { :; }" if shell == "bash" else "function Write-Binstubs {}",
        text, flags=re.M | re.S,
    )
    assert count == 1
    entry.write_text(text, encoding="utf-8")
    if os.name != "nt":
        move = shutil.which("mv")
        assert move
        (seed.tools / "mv").symlink_to(move)

    def run_entry(path: Path, action: str) -> subprocess.CompletedProcess[str]:
        command = (
            [support._host(shell), str(path), action, "--install-dir", str(seed.root)]
            if shell == "bash" else
            [support._host(shell), "-NoProfile", "-File", str(path),
             "-Action", action, "-InstallDir", str(seed.root)]
        )
        return subprocess.run(
            command, capture_output=True, text=True, env=seed.env,
            cwd=seed.root.parent, timeout=40, creationflags=support.FLAGS,
        )

    before = {p.relative_to(seed.root): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    started = time.monotonic()
    result = run_entry(entry, "stamp")
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot = Path((seed.root / "payload-dir").read_text().strip())
    assert snapshot.parent == seed.root / "snapshots"
    for name in (
        "bootstrap-uv.sh", "bootstrap-uv.ps1", "installer-instance-python-version.txt",
        "native_owned.sh", "native_capture.sh", "bootstrap-capture.ps1", "bootstrap-capture.exe",
        "resolve_effective_config.py", "config_schema.py", "config_yaml.py",
    ):
        assert (snapshot / "scripts" / name).is_file(), name
    assert all((seed.root / name).read_bytes() == value for name, value in before.items())
    source.rename(source.with_name("unavailable-source"))
    published = replace(seed, scripts=snapshot / "scripts", support=snapshot / "scripts")
    entry = published.scripts / ("install." + suffix)
    text = entry.read_text()
    marker = "_initialize_source_runtime || exit 1\n" if shell == "bash" else "Initialize-SourceRuntime\n"
    assert text.count(marker) == 1
    probe = "import json,sys; print(json.dumps(sys.executable))"
    stop = (
        f'"$SSH_BOOTSTRAP_PYTHON" -I -B -c {_quote(probe, shell)}\nexit $?\n'
        if shell == "bash" else
        f"& $script:SshInstallerSelection.Python -I -B -c {_quote(probe, shell)}\nexit $LASTEXITCODE\n"
    )
    entry.write_text(text.replace(marker, marker + stop), encoding="utf-8")
    result = run_entry(entry, "provision")
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(json.loads(result.stdout)).resolve() == seed.python
    assert all((seed.root / name).read_bytes() == value for name, value in before.items())
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    record_property("codespaces_installer_seed", json.dumps({
        "plugin": "agent-ssh", "shell": shell, "materialized": materialized, "mode": "snapshot",
        "network": "disabled", "bootstrap_python": "3.12.16", "ambient_calls": 0,
        "samples_seconds": [time.monotonic() - started],
    }, sort_keys=True))


@pytest.mark.skipif(os.name != "nt", reason="Native Windows installer-driver entry")
@pytest.mark.parametrize("shell", ("powershell", "pwsh"))
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-codespaces", "agent-pull-requests"), indirect=True)
def test_codespaces_native_installer_prepares_before_driver(
    seed: Seed, shell: str, materialized: bool,
    record_property: Callable[[str, object], None],
) -> None:
    hidden = seed.uv.with_name("unavailable-" + seed.uv.name)
    seed.uv.rename(hidden)
    destination = seed.root.parent / "user tools"
    seed.env.update(UV_INSTALL_DIR=str(destination), SEED_TEST_UV=str(hidden))
    seed.env.pop("COPILOT_EXTENSIONS_TEST_CONTAINED", None)
    entry = seed.scripts / "installer-bootstrap.ps1"
    text = entry.read_text()
    entry.write_text(text[:text.index("if ($PrepareUv) {")] + (
        "if ($PrepareUv) {\n"
        " [void][IO.Directory]::CreateDirectory($env:UV_INSTALL_DIR)\n"
        " [IO.File]::Copy($env:SEED_TEST_UV,"
        f" (Join-Path $env:UV_INSTALL_DIR '{seed.uv.name}'))\nexit 0\n}}\n"
    ), encoding="utf-8")
    proof = seed.root.parent / "driver-proof.json"
    seed.env["SEED_DRIVER_PROOF"] = str(proof)
    (seed.scripts / "installer_driver.py").write_text(
        "import json,os,sys\nfrom pathlib import Path\n"
        "Path(os.environ['SEED_DRIVER_PROOF']).write_text(json.dumps({"
        "'python':sys.executable,'arguments':sys.argv[1:],"
        "'isolated':sys.flags.isolated,'bytecode':sys.dont_write_bytecode,"
        "'contained':os.environ.get('COPILOT_EXTENSIONS_TEST_CONTAINED')}),encoding='utf-8')\n",
        encoding="utf-8",
    )
    before = {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    started = time.monotonic()
    result = subprocess.run(
        [support._host(shell), "-NoProfile", "-File", str(seed.scripts / "install.ps1"),
         "-Action", "install", "-InstallDir", str(seed.root)],
        capture_output=True, text=True, env=seed.env, cwd=seed.root.parent,
        timeout=40, creationflags=support.FLAGS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads(proof.read_text())
    assert Path(observed["python"]).resolve() == seed.python
    assert observed["isolated"] == 1 and observed["bytecode"]
    assert observed["contained"] is None
    assert observed["arguments"][-2:] == ["--action", "install"]
    assert (destination / seed.uv.name).is_file()
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    assert {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()} == before
    calls = seed.log.read_text().splitlines()
    assert any("python find" in call and "--managed-python" in call for call in calls)
    record_property("codespaces_installer_seed", json.dumps({
        "plugin": seed.scripts.parent.name,
        "shell": shell, "materialized": materialized, "mode": "native-entry",
        "network": "disabled", "bootstrap_python": "3.12.16", "ambient_calls": 0,
        "uv_calls": calls, "samples_seconds": [time.monotonic() - started],
    }, sort_keys=True))
