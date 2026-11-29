"""Logger's standalone helpers select managed Python before reading source."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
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
@pytest.mark.parametrize("seed", ("agent-logger",), indirect=True)
@pytest.mark.parametrize(
    "mode", ("Prepare", "Inspect", "missing-uv", "missing-request", "unprepared",
             "cold-uv", "cold-source-install", "source-install", "source-stamp",
             "plain-stamp", "smoke", "status"),
)
def test_logger_installer_seed(
    seed: Seed, shell: str, materialized: bool, mode: str,
    record_property: Callable[[str, object], None],
) -> None:
    if mode in ("missing-uv", "cold-uv", "cold-source-install", "plain-stamp", "smoke", "status"):
        hidden = seed.uv.with_name("unavailable-" + seed.uv.name)
        seed.uv.rename(hidden)
        seed.env["SEED_TEST_UV"] = str(hidden)
    if os.name == "nt" and mode in ("cold-source-install", "plain-stamp", "smoke"):
        # The independent governance SDK has its own existing setup binding.
        seed.env["COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON"] = str(seed.python)
    if shell == "bash" and mode == "plain-stamp":
        # This version-reader fixture has no contender; locking has its own owner.
        lock = seed.tools / "flock"
        lock.unlink(missing_ok=True)
        lock.write_text(
            '#!/bin/sh\n[ "$#" = 2 ] && [ "$1" = -n ] && [ "$2" = 8 ]\n',
            encoding="utf-8",
        )
        lock.chmod(0o700)
    if mode == "missing-request":
        (seed.support / "installer-instance-python-version.txt").unlink()
    if mode == "unprepared":
        store = seed.root.parent / "empty-store"
        store.mkdir()
        seed.env["UV_PYTHON_INSTALL_DIR"] = str(store)
    if mode in ("cold-uv", "cold-source-install"):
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
    operation = "Prepare" if mode in ("Prepare", "cold-uv") else "Inspect"
    proof = seed.root.parent / "source-proof.json"
    publication = seed.root.parent / "publication-proof.json"
    seed.env.update(SEED_SOURCE_PROOF=str(proof), SEED_PUBLICATION_PROOF=str(publication))
    probe = (
        "import json,sys; print(json.dumps({'python':sys.executable,"
        "'version':list(sys.version_info[:3]),'stdin':sys.stdin.read(),"
        "'isolated':sys.flags.isolated,'bytecode':sys.dont_write_bytecode}))"
    )
    source_mode = mode.removeprefix("cold-")
    if source_mode.startswith("source-") or mode in ("plain-stamp", "smoke", "status"):
        (seed.scripts / "versioned_runtime_source.py").write_text(
            "import json,os,sys\nfrom pathlib import Path\n"
            "Path(os.environ['SEED_SOURCE_PROOF']).write_text(json.dumps({"
            "'python':sys.executable,'isolated':sys.flags.isolated,"
            "'bytecode':sys.dont_write_bytecode}),encoding='utf-8')\n"
            "print(json.dumps({'runtime_version':'1.0.0'}))\n", encoding="utf-8",
        )
        # Observe the real publication caller without publishing fixture commands.
        (seed.scripts / "command_binding.py").write_text(
            "import json,os,sys\nfrom pathlib import Path\n"
            "Path(os.environ['SEED_PUBLICATION_PROOF']).write_text(json.dumps({"
            "'python':sys.executable,'arguments':sys.argv[1:]}),encoding='utf-8')\n",
            encoding="utf-8",
        )
        if mode not in ("plain-stamp", "smoke"):
            seed.env["COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN"] = "fixture"
        if mode not in ("cold-source-install", "plain-stamp", "smoke"):
            seed.env["COPILOT_EXTENSIONS_COMMAND_LIFECYCLE"] = "1"
        if mode == "smoke":
            seed.env.update(COPILOT_PLUGIN_INSTALL_SMOKE="1", COPILOT_PLUGIN_INSTALL_SMOKE_SLEEP="0")
        entry = seed.scripts / ("install.sh" if shell == "bash" else "install.ps1")
        text = entry.read_text()
        marker = (
            "    install|update|provision|stamp) _initialize_source_runtime || exit 1 ;;"
            if shell == "bash" else
            "    if ($Action -in @('install', 'update', 'provision', 'stamp')) { Initialize-SourceRuntime }"
        )
        assert text.count(marker) == 1
        if source_mode.startswith("source-"):
            text = text.replace(marker, marker.replace(" ;;", "; exit 0 ;;") if shell == "bash" else
                                marker.replace("Initialize-SourceRuntime }", "Initialize-SourceRuntime; exit 0 }"))
        if mode == "status":
            marker = "# === install-contract:v4 self-stage -- keep byte-identical across plugins ==="
            assert text.count(marker) == 1
            text = text[:text.index(marker)] + "exit 0\n"
        elif mode == "plain-stamp":
            if shell == "bash":
                marker = "_ensure_uv_index() {"
                assert text.count(marker) == 1
                text = text[:text.index(marker)] + "exit 0\n"
            else:
                marker = "    if ($Action -ne 'status') { Enter-LoggerInstallLock }"
                assert text.count(marker) == 1
                text = text.replace(marker, marker + "\n    exit 0")
        entry.write_text(text, encoding="utf-8")
        action = (
            "stamp" if mode == "plain-stamp" else
            "install" if mode == "smoke" else source_mode.removeprefix("source-")
        )
        command = (
            [support._host(shell), str(entry), action, "--install-dir", str(seed.root)]
            if shell == "bash" else
            [support._host(shell), "-NoProfile", "-File", str(entry),
             "-Action", action, "-InstallDir", str(seed.root)]
        )
    elif shell == "bash":
        code = (
            "set -euo pipefail\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.sh', shell)}\n"
            f"{support._bootstrap(seed.scripts.parent, shell)}\n"
            f"_initialize_logger_bootstrap {operation}\n"
            f'"$(_bootstrap_python)" -I -B -c {_quote(probe, shell)}\n'
        )
        command = [support._host(shell), "--noprofile", "--norc", "-c", code]
    else:
        code = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f". {_quote(seed.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {_quote(seed.scripts / 'installer-bootstrap.ps1', shell)}\n"
            "$WheelProfile=''\n$script:LoggerInstallerSelection=$null\n"
            f"{support._bootstrap(seed.scripts.parent, shell)}\n"
            f"Initialize-LoggerBootstrap -Operation {operation}\n"
            f"& (Get-BootstrapPython) -I -B -c {_quote(probe, shell)}\nexit $LASTEXITCODE\n"
        )
        harness = seed.scripts / "seed-probe.ps1"
        harness.write_text(code, encoding="utf-8")
        command = [support._host(shell), "-NoProfile", "-File", str(harness)]
    started = time.monotonic()
    result = subprocess.run(
        command, input="caller input\n", capture_output=True, text=True,
        env=seed.env, cwd=seed.root.parent, timeout=40, creationflags=support.FLAGS,
    )
    success = mode not in ("missing-uv", "missing-request", "unprepared")
    assert (result.returncode == 0) == success, result.stdout + result.stderr
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    after = {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    if mode == "plain-stamp":
        assert after.pop(str(seed.root / ".install.lock")) == b""
    elif mode == "smoke":
        observed_smoke = json.loads(after.pop(str(seed.root / "smoke.json")))
        assert Path(observed_smoke["ran_from"]) == seed.scripts
        assert observed_smoke["grandchild_pid"] == 0
    assert after == before
    if mode in ("Prepare", "Inspect", "cold-uv"):
        observed = json.loads(result.stdout)
        assert Path(observed["python"]).resolve() == seed.python
        assert observed["version"] == [3, 11, 18]
        assert observed["stdin"] == "caller input\n"
        assert observed["isolated"] == 1 and observed["bytecode"]
    elif source_mode.startswith("source-"):
        observed = json.loads(proof.read_text())
        assert Path(observed["python"]).resolve() == seed.python
        assert observed["isolated"] == 1 and observed["bytecode"]
        if mode == "cold-source-install":
            assert not publication.exists()
        else:
            admitted = json.loads(publication.read_text())
            assert Path(admitted["python"]).resolve() == seed.python
            assert "--check-lifecycle" in admitted["arguments"]
    else:
        assert not proof.exists() and not publication.exists()
    calls = seed.log.read_text().splitlines() if seed.log.exists() else []
    assert not any(" pip " in call or " run " in call for call in calls)
    if mode not in ("Prepare", "cold-uv", "cold-source-install", "source-install"):
        assert not any("python install" in call for call in calls)
    if mode in ("status", "plain-stamp", "smoke"):
        assert not calls
    elif success:
        assert any(
            "python find --no-project --system --managed-python --no-python-downloads cpython@3.11.18"
            in call for call in calls
        )
    record_property("logger_installer_seed", json.dumps({
        "shell": shell, "materialized": materialized, "mode": mode,
        "network": "disabled", "bootstrap_python": "3.11.18", "ambient_calls": 0,
        "uv_calls": calls, "samples_seconds": [time.monotonic() - started],
    }, sort_keys=True))


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-logger",), indirect=True)
def test_logger_published_snapshot_keeps_bootstrap_support(
    seed: Seed, shell: str, materialized: bool,
    record_property: Callable[[str, object], None],
) -> None:
    before = {p.relative_to(seed.root): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()}
    if shell == "bash":
        move = shutil.which("mv")
        assert move
        (seed.tools / "mv").symlink_to(move)
        names = (
            "publish_payload_snapshot", "_materialize_snapshot_libs",
            "_materialize_snapshot_engine", "_resolve_snapshot_engine_source",
            "_rewrite_snapshot_engine_ref",
        )
        program = (
            "set -euo pipefail\n"
            f"SCRIPT_DIR={_quote(seed.scripts, shell)}\nPLUGIN_DIR=\"$SCRIPT_DIR/..\"\n"
            f"INSTALL_DIR={_quote(seed.root, shell)}\nSRC_VERSION=fixture-snapshot\n"
            "SOURCE_RUNTIME_IDENTITY=''\n"
            "_assert_source_runtime() { :; }\n_publish_snapshot_source() { test -d \"$1\"; }\n"
            "ok() { :; }\n_fail() { printf '%s\\n' \"$1\" >&2; }\n"
            + "\n".join(_function(seed, shell, name) for name in names)
            + "\npublish_payload_snapshot\n"
        )
    else:
        names = (
            "Copy-InstallerStageDirectory", "Publish-PayloadSnapshot",
            "Materialize-SnapshotLibs", "Materialize-SnapshotInstallerEngine",
            "Resolve-SnapshotInstallerEngineSource",
        )
        program = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f"$ScriptDir={_quote(seed.scripts, shell)}\n$PluginDir=Split-Path -Parent $ScriptDir\n"
            f"$InstallDir={_quote(seed.root, shell)}\n$SrcVersion='fixture-snapshot'\n"
            "$script:SourceRuntimeIdentity=$null\n"
            "function Assert-SourceRuntime {}\nfunction Write-Ok {}\n"
            "function Publish-SnapshotSource { param($SnapshotDir) if (-not (Test-Path $SnapshotDir)) { throw 'missing' } }\n"
            + "\n".join(_function(seed, shell, name) for name in names)
            + "\nPublish-PayloadSnapshot | Out-Null\n"
        )
    started = time.monotonic()
    result = _run(seed, shell, program)
    assert result.returncode == 0, result.stdout + result.stderr
    snapshot = Path((seed.root / "payload-dir").read_text().rstrip("\r\n"))
    assert snapshot == seed.root / "snapshots/fixture-snapshot"
    assert (seed.root / "stamped-version").read_text().strip() == "fixture-snapshot"
    assert all((seed.root / name).read_bytes() == value for name, value in before.items())
    source = seed.scripts.parents[2]
    source.rename(source.with_name("unavailable-source"))
    published = replace(seed, scripts=snapshot / "scripts", support=snapshot / "scripts")
    provider = published.scripts / ("bootstrap-uv.sh" if shell == "bash" else "bootstrap-uv.ps1")
    text = provider.read_text()
    if "CODESPACES_UNINSTALL_UV_LOG" not in text:
        invocation = '    exec "$@"\n' if shell == "bash" else "    $result = & $InvokeCaptured @options\n"
        observation = (
            '    printf "%s\\n" "$*" >> "$CODESPACES_UNINSTALL_UV_LOG"\n' if shell == "bash" else
            '    [IO.File]::AppendAllText($env:CODESPACES_UNINSTALL_UV_LOG, ($Arguments -join " ") + "`n")\n'
        )
        assert text.count(invocation) == 1
        provider.write_text(text.replace(invocation, observation + invocation), encoding="utf-8")
    if shell == "bash":
        program = (
            "set -euo pipefail\n"
            f". {_quote(published.scripts / 'installer-bootstrap.sh', shell)}\n"
            f"{support._bootstrap(snapshot, shell)}\n_initialize_logger_bootstrap Inspect\n"
            '"$(_bootstrap_python)" -I -B -c \'import json,sys; print(json.dumps(sys.executable))\'\n'
        )
    else:
        program = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f". {_quote(published.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {_quote(published.scripts / 'installer-bootstrap.ps1', shell)}\n"
            "$WheelProfile=''\n$script:LoggerInstallerSelection=$null\n"
            f"{support._bootstrap(snapshot, shell)}\nInitialize-LoggerBootstrap -Operation Inspect\n"
            "& (Get-BootstrapPython) -I -B -c 'import json,sys; print(json.dumps(sys.executable))'\n"
            "exit $LASTEXITCODE\n"
        )
    result = _run(published, shell, program)
    assert result.returncode == 0, result.stdout + result.stderr
    assert Path(json.loads(result.stdout)).resolve() == seed.python
    for name in ("UV_CONFIG_FILE", "UV_NO_MANAGED_PYTHON", "UV_PYTHON"):
        published.env.pop(name, None)
    published.env["PIP_INDEX_URL"] = "https://snapshot.example.invalid/simple"
    if shell == "bash":
        feed_program = (
            "set -euo pipefail\n"
            f". {_quote(published.scripts / 'installer-bootstrap.sh', shell)}\n"
            f"{support._bootstrap(snapshot, shell)}\n_initialize_logger_bootstrap Inspect\n"
            "UV_CMD=\"$LOGGER_UV\"\nchg() { :; }\n"
            "_fail() { printf '%s\\n' \"$1\" >&2; }\n"
            + _function(published, shell, "_ensure_uv_index") + "\n"
            + '_ensure_uv_index\nprintf "%s\\n" "$UV_DEFAULT_INDEX"\n'
        )
    else:
        feed_program = (
            "$ErrorActionPreference='Stop'\nSet-StrictMode -Version 2\n"
            f". {_quote(published.scripts / 'versioned_runtime_native.ps1', shell)}\n"
            f". {_quote(published.scripts / 'installer-engine.ps1', shell)}\n"
            f". {_quote(published.scripts / 'installer-bootstrap.ps1', shell)}\n"
            "$WheelProfile=''\n"
            f"{support._bootstrap(snapshot, shell)}\nInitialize-LoggerBootstrap -Operation Inspect\n"
            "function Write-Changed {}\n"
            + _function(published, shell, "Ensure-UvIndex") + "\n"
            + "Ensure-UvIndex -UvCommand $script:LoggerInstallerSelection.Uv\n$env:UV_DEFAULT_INDEX\n"
        )
    result = _run(published, shell, feed_program)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "https://snapshot.example.invalid/simple"
    assert not Path(seed.env["AMBIENT_MARKER"]).exists()
    calls = seed.log.read_text().splitlines()
    assert not any("python install" in call or " pip " in call or " run " in call for call in calls)
    record_property("logger_installer_seed", json.dumps({
        "shell": shell, "materialized": materialized, "mode": "snapshot",
        "network": "disabled", "bootstrap_python": "3.11.18", "ambient_calls": 0,
        "uv_calls": calls, "samples_seconds": [time.monotonic() - started],
    }, sort_keys=True))
