"""Prepared Bridge removal retains state and never falls back to ambient Python."""
from __future__ import annotations

from collections.abc import Callable
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from test_codespaces_installer_bootstrap import (
    Seed, _quote, prepared_uninstall_python as prepared_uninstall_python,
    seed as seed, support,
)
from test_codespaces_installer_construction import _function, _run

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize(
    "mode", ("remove", "remove-versioned", "preview", "missing-uv", "missing-python",
             "missing-provider", "internal-bootstrap", "foreign"),
)
def test_bridge_prepared_uninstall(
    tmp_path: Path, shell: str, materialized: bool, mode: str,
    prepared_uninstall_python: tuple[Path, Path, Path],
    record_property: Callable[[str, object], None],
) -> None:
    support.prepared_uninstall_case(
        tmp_path, shell, materialized, mode, prepared_uninstall_python, record_property,
        plugin="agent-bridge",
    )


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("caller", ("selector", "stop-admission"))
def test_bridge_removal_uses_addressed_roots_cached_uv(
    seed: Seed, shell: str, materialized: bool, caller: str,
) -> None:
    cached = seed.root / "tool" / seed.uv.name
    cached.parent.mkdir()
    shutil.move(seed.uv, cached)
    before = {str(path): path.read_bytes() for path in seed.root.rglob("*") if path.is_file()}
    if shell == "bash":
        invocation = (
            '_uninstall_external_python "$INSTALL_DIR"' if caller == "selector" else
            "printf '%s\\n' 'LoadState=not-found' 'ActiveState=inactive' 'FragmentPath=' "
            "'DropInPaths=' 'ExecStart=' 'WorkingDirectory=' | "
            '_bridge_uninstall_tool check-effective-unit --unit "$UNIT"'
        )
        unit = seed.root.parent / "fixture.service"
        unit.write_text(
            f"[Service]\nExecStart={seed.root}/versions/fixture/bin/python -m agent_bridge start\n"
            f"WorkingDirectory={seed.root}\n", encoding="utf-8",
        )
        program = (
            "set -euo pipefail\n"
            f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
            f"INSTALL_DIR={_quote(seed.root, shell)}\n"
            f"UNIT={_quote(unit, shell)}\n"
            '. "$SCRIPT_DIR/uninstall-runtime.sh"\n'
            + _function(seed, shell, "_bridge_uninstall_tool") + "\n"
            "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
            'before_path="$PATH"\n' + invocation + "\n"
            '[[ "$PATH" == "$before_path" ]]\n'
        )
    else:
        invocation = (
            "Get-FiniteUninstallPython -InstallRoot $InstallDir" if caller == "selector" else
            "Invoke-FiniteRuntimeUninstall -InstallRoot $InstallDir -Check"
        )
        program = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f"$InstallDir={_quote(seed.root, shell)}\n"
            f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {_quote(seed.scripts / 'uninstall-runtime.ps1', shell)}\n"
            "$beforePath=$env:PATH\n" + invocation + "\n"
            "if ($beforePath -cne $env:PATH) { throw 'Caller PATH changed' }\n"
        )
    result = _run(seed, shell, program)
    assert result.returncode == 0, result.stdout + result.stderr
    if caller == "selector":
        assert Path(result.stdout.strip()).resolve() == seed.python.resolve()
    elif shell == "bash":
        assert result.stdout.strip() == "unloaded"
    assert all(Path(path).read_bytes() == value for path, value in before.items())
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    calls = seed.log.read_text().splitlines()
    assert any("python find" in call and "--no-python-downloads" in call for call in calls)
    assert not any("python install" in call or " run " in call for call in calls)


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("closure", ("executable", "prefix", "base-prefix"))
def test_bridge_removal_rejects_runtime_owned_python_metadata(
    seed: Seed, shell: str, materialized: bool, closure: str,
) -> None:
    internal = seed.root / "fixture-runtime"
    result = subprocess.run(
        [str(seed.python), "-I", "-B", "-m", "venv", "--copies", "--without-pip", str(internal)],
        capture_output=True, text=True, timeout=15, check=False,
        creationflags=support.FLAGS,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    candidate = internal / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if closure == "executable":
        alias = seed.root.parent / "outside-alias"
        support._link(alias, internal)
        candidate = alias / candidate.relative_to(internal)
    else:
        external = seed.root.parent / "external"
        result = subprocess.run(
            [str(seed.python), "-I", "-B", "-m", "venv", "--copies", "--without-pip", str(external)],
            capture_output=True, text=True, timeout=15, check=False,
            creationflags=support.FLAGS,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        # Model independently reported prefix metadata without replacing the real probe.
        site = external / ("Lib/site-packages" if os.name == "nt" else "lib/python3.11/site-packages")
        (site / "sitecustomize.py").write_text(
            f"import sys\nsys.{closure.replace('-', '_')}={str(internal)!r}\n",
            encoding="utf-8",
        )
        candidate = external / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    evidence = subprocess.run(
        [str(candidate), "-I", "-B", "-c",
         "import json,sys; print(json.dumps([sys.executable,sys.prefix,sys.base_prefix]))"],
        capture_output=True, text=True, timeout=15, check=False,
        creationflags=support.FLAGS,
    )
    assert evidence.returncode == 0, evidence.stdout + evidence.stderr
    fields = json.loads(evidence.stdout)
    index = {"executable": 0, "prefix": 1, "base-prefix": 2}[closure]
    assert Path(fields[index]).resolve().is_relative_to(seed.root.resolve())
    before = {str(path): path.read_bytes() for path in seed.root.rglob("*") if path.is_file()}
    provider = seed.support / ("bootstrap-uv.sh" if shell == "bash" else "bootstrap-uv.ps1")
    text = provider.read_text(encoding="utf-8")
    if shell == "bash":
        text += "\nresolve_uv_bootstrap_python() { printf '%s\\n' " + _quote(candidate, shell) + "; }\n"
        program = (
            "set -euo pipefail\n"
            f"SCRIPT_DIR={_quote(seed.scripts, shell)}\n"
            f"INSTALL_DIR={_quote(seed.root, shell)}\n"
            f"PLUGIN_DIR={_quote(seed.scripts.parent, shell)}\n"
            '. "$SCRIPT_DIR/uninstall-runtime.sh"\n'
            "_fail() { printf '%s\\n' \"$1\" >&2; }\n_finite_runtime_uninstall --check\n"
        )
    else:
        text += (
            "\nfunction Resolve-UvBootstrapPython { [pscustomobject]@{Status='selected';Python="
            + _quote(candidate, shell) + "} }\n"
        )
        program = (
            "$ErrorActionPreference='Stop'\n"
            f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {_quote(seed.scripts / 'uninstall-runtime.ps1', shell)}\n"
            f"Invoke-FiniteRuntimeUninstall -InstallRoot {_quote(seed.root, shell)} -Check\n"
        )
    provider.write_text(text, encoding="utf-8")
    result = _run(seed, shell, program)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "prepared uv-managed" in result.stdout + result.stderr
    assert all(Path(path).read_bytes() == value for path, value in before.items())
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()


def native_removal_driver_case(
    seed: Seed, shell: str, materialized: bool, scenario: str,
    *, actual_entry: bool = True,
) -> None:
    cached = seed.root / "tool" / seed.uv.name
    cached.parent.mkdir()
    if scenario != "missing-uv":
        shutil.move(seed.uv, cached)
    else:
        seed.uv.unlink()
    receipt = seed.root.parent / "driver-reached.json"
    counter = seed.root.parent / "selection-count"
    stalled = seed.root.parent / "stalled-selection-pid"
    seed.env["BRIDGE_DRIVER_RECEIPT"] = str(receipt)
    seed.env.pop("COPILOT_EXTENSIONS_TEST_CONTAINED")
    (seed.scripts / "installer_driver.py").write_text(
        "import json,os,sys\nfrom pathlib import Path\n"
        "assert os.environ.get('COPILOT_EXTENSIONS_TEST_CONTAINED') != '1'\n"
        "Path(os.environ['BRIDGE_DRIVER_RECEIPT']).write_text(json.dumps({"
        "'python':sys.executable,'arguments':sys.argv[1:]}))\n",
        encoding="utf-8",
    )
    if scenario == "stalled-driver-selection":
        seed.env["BRIDGE_SELECTION_COUNT"] = str(counter)
        provider = seed.support / "bootstrap-uv.ps1"
        text = provider.read_text(encoding="utf-8")
        needle = "    $result = & $InvokeCaptured @options\n"
        assert text.count(needle) == 1
        stall = (
            "import os,time; from pathlib import Path; "
            f"Path({str(stalled)!r}).write_text(str(os.getpid())); time.sleep(30)"
        )
        text = text.replace(needle, (
            "    if ($Arguments.Count -ge 2 -and $Arguments[0] -eq 'python' -and $Arguments[1] -eq 'find') {\n"
            "        $count = if (Test-Path -LiteralPath $env:BRIDGE_SELECTION_COUNT) {\n"
            "            [int][IO.File]::ReadAllText($env:BRIDGE_SELECTION_COUNT)\n"
            "        } else { 0 }\n"
            "        $count++; [IO.File]::WriteAllText($env:BRIDGE_SELECTION_COUNT, [string]$count)\n"
            "        if ($count -eq 2) {\n"
            f"            $options.FilePath={_quote(seed.python, shell)}\n"
            f"            $options.ArgList=@('-I','-S','-B','-c',{_quote(stall, shell)})\n"
            "        }\n"
            "    }\n" + needle
        ))
        provider.write_text(text, encoding="utf-8")
        bootstrap = seed.scripts / "installer-bootstrap.ps1"
        text = bootstrap.read_text(encoding="utf-8")
        needle = "    $budget = [Math]::Min($budget, $TimeoutMilliseconds)\n"
        assert text.count(needle) == 1
        bootstrap.write_text(
            text.replace(needle, needle + "    $budget = [Math]::Min($budget, 4000)\n"),
            encoding="utf-8",
        )
    before = {str(path): path.read_bytes() for path in seed.root.rglob("*") if path.is_file()}
    started = time.monotonic()
    program = (
        f"& {_quote(seed.scripts / 'install.ps1', shell)} -Action uninstall "
        f"-InstallDir {_quote(seed.root, shell)}\nexit $LASTEXITCODE\n"
    )
    if not actual_entry:
        text = (seed.scripts / "install.ps1").read_text(encoding="utf-8")
        start = text.index("$driverEntry = Initialize-BridgeBootstrap")
        fragment = text[start:text.index("\n        } else {", start)]
        program = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
            f"$driverPayload={_quote(seed.scripts.parent, shell)}\n"
            f"$driverRoot={_quote(seed.root, shell)}\n$InstallDir=$driverRoot\n"
            "$Action='uninstall'\n$driverOptions=@()\n" + fragment
            + "\nexit $driverEntry.ExitCode\n"
        )
    result = _run(seed, shell, program)
    success = scenario == "cached-uv"
    assert (result.returncode == 0) is success, result.stdout + result.stderr
    assert receipt.exists() is success
    if success:
        record = json.loads(receipt.read_text())
        assert Path(record["python"]).resolve() == seed.python.resolve()
        arguments = record["arguments"]
        assert arguments[arguments.index("--root") + 1] == str(seed.root)
        assert arguments[arguments.index("--action") + 1] == "uninstall"
    if scenario == "stalled-driver-selection":
        assert counter.read_text() == "2"
        assert time.monotonic() - started < 8, result.stdout + result.stderr
        pid = int(stalled.read_text())
        retired = subprocess.run(
            [support._host(shell), "-NoProfile", "-NonInteractive", "-Command",
             f"if (Get-Process -Id {pid} -ErrorAction SilentlyContinue) {{ exit 1 }}; exit 0"],
            capture_output=True, text=True, timeout=10, check=False,
            creationflags=support.FLAGS,
        )
        assert retired.returncode == 0, retired.stdout + retired.stderr
    assert all(Path(path).read_bytes() == value for path, value in before.items())
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()


@pytest.mark.parametrize("shell", support.HOSTS[:2])
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-bridge",), indirect=True)
@pytest.mark.parametrize("scenario", ("missing-uv", "cached-uv", "stalled-driver-selection"))
def test_bridge_native_removal_driver_uses_cached_uv_before_dispatch(
    seed: Seed, shell: str, materialized: bool, scenario: str,
) -> None:
    native_removal_driver_case(seed, shell, materialized, scenario)
