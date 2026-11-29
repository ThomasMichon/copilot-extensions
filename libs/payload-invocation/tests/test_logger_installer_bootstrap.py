"""Logger's standalone helpers select managed Python before reading source."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import subprocess
import time

import pytest

from test_codespaces_installer_bootstrap import (
    Seed, _quote, prepared_uninstall_python as prepared_uninstall_python,
    seed as seed, support,
)

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
]


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-logger",), indirect=True)
@pytest.mark.parametrize(
    "mode", ("Prepare", "Inspect", "missing-uv", "missing-request", "unprepared",
             "cold-uv", "cold-source-install", "source-install", "source-stamp", "status"),
)
def test_logger_installer_seed(
    seed: Seed, shell: str, materialized: bool, mode: str,
    record_property: Callable[[str, object], None],
) -> None:
    if mode in ("missing-uv", "cold-uv", "cold-source-install", "status"):
        hidden = seed.uv.with_name("unavailable-" + seed.uv.name)
        seed.uv.rename(hidden)
        seed.env["SEED_TEST_UV"] = str(hidden)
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
    if source_mode.startswith("source-") or mode == "status":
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
        seed.env.update(
            COPILOT_EXTENSIONS_RUNTIME_SOURCE_PIN="fixture",
        )
        if mode != "cold-source-install":
            seed.env["COPILOT_EXTENSIONS_COMMAND_LIFECYCLE"] = "1"
        entry = seed.scripts / ("install.sh" if shell == "bash" else "install.ps1")
        text = entry.read_text()
        marker = (
            "    install|update|provision|stamp) _initialize_source_runtime || exit 1 ;;"
            if shell == "bash" else
            "    if ($Action -in @('install', 'update', 'provision', 'stamp')) { Initialize-SourceRuntime }"
        )
        assert text.count(marker) == 1
        text = text.replace(marker, marker.replace(" ;;", "; exit 0 ;;") if shell == "bash" else
                            marker.replace("Initialize-SourceRuntime }", "Initialize-SourceRuntime; exit 0 }"))
        if mode == "status":
            marker = "# === install-contract:v4 self-stage -- keep byte-identical across plugins ==="
            assert text.count(marker) == 1
            text = text[:text.index(marker)] + "exit 0\n"
        entry.write_text(text, encoding="utf-8")
        action = source_mode.removeprefix("source-")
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
    assert {str(p): p.read_bytes() for p in seed.root.rglob("*") if p.is_file()} == before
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
    if mode == "status":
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
