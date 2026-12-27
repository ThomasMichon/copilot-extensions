"""Regression tests for batched native uninstall removal and nested-engine census deduplication."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
SOURCE = REPO / "libs" / "installer-engine" / "installer_engine_uninstall.py"
INDEX_INSTALL_PS1 = REPO / "plugins" / "agent-index" / "scripts" / "install.ps1"


def _load_uninstall_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_test_uninstall_batch_subject", SOURCE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_native_remove_batch_executes_multiple_directories_in_one_shell_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_uninstall_module()
    payload = tmp_path / "payload"
    engine = payload / "scripts" / ("installer-engine.ps1" if os.name == "nt" else "installer-engine.sh")
    engine.parent.mkdir(parents=True)
    engine.write_text("# engine\n", encoding="utf-8")

    calls: list[tuple[list[str], float]] = []

    def fake_run(_payload: Path, command: list[str], *, timeout: float = 45) -> str:
        calls.append((command, timeout))
        return ""

    monkeypatch.setattr(module, "_run", fake_run)
    ops = [
        (tmp_path / "runtime" / "versions", ("1.0",)),
        (tmp_path / "runtime" / "snapshots", ("1.0",)),
        (tmp_path / "runtime", ("current-version", "stamped-version")),
        (tmp_path / "runtime", ()),
        (tmp_path / "runtime", ("deploy-manifest.json",)),
    ]
    module._native_remove_batch(payload, "pwsh" if os.name == "nt" else "/bin/bash", ops)

    assert len(calls) == 1
    command, timeout = calls[0]
    assert timeout == 90
    if os.name == "nt":
        script = command[-1]
        assert script.count("Remove-InstallRuntimeContent -InstallRoot ") == 4
        assert script.index("versions") < script.index("snapshots") < script.index("current-version")
        assert script.index("current-version") < script.index("deploy-manifest.json")
    else:
        assert "|| exit 1" in command[2]
        assert command[4:] == [
            str(engine),
            "1", str(tmp_path / "runtime" / "versions"), "1.0",
            "1", str(tmp_path / "runtime" / "snapshots"), "1.0",
            "2", str(tmp_path / "runtime"), "current-version", "stamped-version",
            "1", str(tmp_path / "runtime"), "deploy-manifest.json",
        ]


def test_native_remove_batch_chunks_oversized_windows_commands_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_uninstall_module()
    payload = tmp_path / "payload"
    engine = payload / "scripts" / "installer-engine.ps1"
    engine.parent.mkdir(parents=True)
    engine.write_text("# engine\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(_payload: Path, command: list[str], *, timeout: float = 45) -> str:
        assert timeout == 90
        calls.append(command)
        return ""

    monkeypatch.setattr(module, "os", SimpleNamespace(name="nt", path=os.path))
    monkeypatch.setattr(module, "_dependency", lambda _p, _name: engine)
    monkeypatch.setattr(module, "_run", fake_run)

    ops = [
        (tmp_path / f"dir_{index:03d}" / ("a" * 80), (f"entry_{index:03d}",))
        for index in range(180)
    ]
    module._native_remove_batch(payload, "pwsh.exe", ops)

    assert len(calls) >= 2
    assert all(len(command[-1]) <= 16500 for command in calls)
    observed: list[str] = []
    for command in calls:
        assert command[-1].startswith("$ErrorActionPreference='Stop';")
        observed.extend(re.findall(r"entry_\d{3}", command[-1]))
    assert observed == [f"entry_{index:03d}" for index in range(180)]


def test_nested_engine_cleanup_runs_single_consumer_scan_and_still_refuses_engine_consumers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_uninstall_module()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    root = home / ".agent-index"
    engine = root / "engine"
    for target, service in ((root, "agent-index"), (engine, "agent-index-engine")):
        (target / "versions" / "1.0").mkdir(parents=True)
        (target / "versions" / "1.0" / "code").write_bytes(b"runtime")
        (target / "deploy-manifest.json").write_text(json.dumps({
            "schema_version": 3, "service": service, "source": {"plugin": "agent-index", "kind": "local"},
        }), encoding="utf-8")

    payload = REPO / "plugins" / "agent-index"
    host = (shutil.which("pwsh") or shutil.which("powershell.exe")) if os.name == "nt" else shutil.which("bash")
    assert host is not None

    inspected_roots: list[Path] = []
    batched_ops: list[list[tuple[Path, tuple[str, ...]]]] = []

    def fake_inspect(
        _payload: Path, scan_root: Path, _shell: str, _profile: Any, *, descendants: bool = False,
    ) -> list[dict[str, Any]]:
        inspected_roots.append(scan_root)
        return [{
            "pid": os.getpid(), "ppid": os.getppid(), "image": sys.executable,
            "command": "python -I -B installer_engine_uninstall.py",
        }]

    monkeypatch.setattr(module, "inspect_processes", fake_inspect)
    monkeypatch.setattr(
        module, "_native_remove_batch",
        lambda _p, _s, ops: batched_ops.append(list(ops)),
    )

    result = module.cleanup(payload, "agent-index", root, host, remove_runtime=True)
    assert result["status"] == "removed"
    assert inspected_roots == [root]
    assert len(batched_ops) == 1
    assert any(directory == engine / "versions" for directory, _ in batched_ops[0])

    # Confirm the single scan still refuses both rooted engine processes and agent_index_engine modules.
    for rogue in (
        {"pid": 99991, "ppid": 1, "image": str(engine / "versions" / "1.0" / "python"), "command": "python"},
        {"pid": 99992, "ppid": 1, "image": sys.executable, "command": "python -m agent_index_engine serve"},
    ):
        monkeypatch.setattr(
            module, "inspect_processes",
            lambda _p, _r, _s, _pr, *, descendants=False, row=rogue: [
                {"pid": os.getpid(), "ppid": os.getppid(), "image": sys.executable, "command": "inspector"},
                row,
            ],
        )
        with pytest.raises(module.UninstallRefused):
            module.cleanup(payload, "agent-index", root, host, check_consumers=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell Invoke-IndexFiniteUninstall cache")
@pytest.mark.parametrize("shell_name", ("pwsh", "powershell.exe"))
def test_index_finite_uninstall_caches_validated_python_per_root(
    tmp_path: Path, shell_name: str,
) -> None:
    executable = shutil.which(shell_name)
    if executable is None:
        pytest.skip(f"{shell_name} unavailable")
    source = INDEX_INSTALL_PS1.read_text(encoding="utf-8-sig")
    match = re.search(r"(?ms)^function Invoke-IndexFiniteUninstall\b.*?^\}", source)
    assert match is not None

    helper_dir = tmp_path / "scripts"
    helper_dir.mkdir()
    (helper_dir / "versioned_runtime_native.ps1").write_text("", encoding="utf-8")
    (helper_dir / "installer_engine_uninstall.py").write_text("# stub\n", encoding="utf-8")
    fake_py = tmp_path / "prepared-python.exe"
    fake_py.write_bytes(b"stub")
    other_py = tmp_path / "other-python.exe"
    other_py.write_bytes(b"stub")

    def ps_quote(value: object) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    func_body = match.group(0).replace("$PSScriptRoot", ps_quote(helper_dir))
    harness = tmp_path / "check-cache.ps1"
    harness.write_text(
        "Set-StrictMode -Version 2.0\n"
        "$ErrorActionPreference = 'Stop'\n"
        f"$script:InstallerDependencyPolicy = {ps_quote(helper_dir / 'policy.py')}\n"
        "$script:probeCalls = @()\n"
        "$script:invocations = @()\n"
        f"$script:nextPy = {ps_quote(fake_py)}\n"
        "function Get-FiniteUninstallPython {\n"
        "    param([string]$InstallRoot)\n"
        "    $script:probeCalls += $InstallRoot\n"
        "    return $script:nextPy\n"
        "}\n"
        "function Invoke-Hidden {\n"
        "    param([string]$FilePath, [string[]]$ArgList, [ref]$ErrorOutput)\n"
        "    $script:invocations += @{ python = $FilePath; mode = $ArgList[-1] }\n"
        "    $global:LASTEXITCODE = 0\n"
        "    return ''\n"
        "}\n"
        + func_body + "\n"
        + f"$rootA = {ps_quote(tmp_path / 'rootA')}\n"
        + f"$rootB = {ps_quote(tmp_path / 'rootB')}\n"
        + "Invoke-IndexFiniteUninstall -Root $rootA -Mode '--check'\n"
        + "Invoke-IndexFiniteUninstall -Root $rootA -Mode '--check'\n"
        + "Invoke-IndexFiniteUninstall -Root $rootA -Mode '--remove-runtime'\n"
        + "Invoke-IndexFiniteUninstall -Root $rootB -Mode '--check'\n"
        + f"[IO.File]::Delete({ps_quote(fake_py)})\n"
        + f"$script:nextPy = {ps_quote(other_py)}\n"
        + "Invoke-IndexFiniteUninstall -Root $rootA -Mode '--remove-runtime'\n"
        + "@{ probes = $script:probeCalls; invocations = $script:invocations } | ConvertTo-Json -Depth 4 -Compress\n",
        encoding="utf-8-sig",
    )
    res = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    data = json.loads(res.stdout)
    # rootA probed once across 3 calls, rootB probed once, then rootA re-probed after cached file vanished.
    assert data["probes"] == [str(tmp_path / "rootA"), str(tmp_path / "rootB"), str(tmp_path / "rootA")]
    assert [item["mode"] for item in data["invocations"]] == [
        "--check", "--check", "--remove-runtime", "--check", "--remove-runtime",
    ]
    assert data["invocations"][-1]["python"] == str(other_py)
