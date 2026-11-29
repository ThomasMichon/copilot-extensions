"""Prepared-only Logger removal with real native callers and preserved state."""
from __future__ import annotations

from collections.abc import Callable
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

_path = (
    Path(__file__).resolve().parents[2]
    / "agent-codespaces/tests/native_uninstall/test_external_uninstall_interpreter.py"
)
_spec = importlib.util.spec_from_file_location("_logger_prepared_uninstall_support", _path)
assert _spec is not None and _spec.loader is not None
support = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = support
_spec.loader.exec_module(support)
prepared_uninstall_python = support.prepared_uninstall_python


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("mode", (
    "remove", "remove-versioned", "preview", "missing-uv", "missing-python",
    "missing-provider", "internal-bootstrap", "foreign",
))
def test_logger_prepared_uninstall_preserves_state_without_ambient_python(
    tmp_path: Path, shell: str, materialized: bool, mode: str,
    prepared_uninstall_python: tuple[Path, Path, Path],
    record_property: Callable[[str, object], None],
) -> None:
    host = support._host(shell)
    uv, bootstrap, store = prepared_uninstall_python
    payload, root, internal, durable = support._case(
        tmp_path, "agent-logger", "versions" if mode == "remove-versioned" else ".venv",
    )
    root.chmod(0o700)
    (root / ".install.lock").touch()
    support_root = support._prepared_payload(payload, materialized, shell)
    if mode == "foreign":
        manifest = root / "deploy-manifest.json"
        data = json.loads(manifest.read_text())
        data["service"] = "foreign-product"
        manifest.write_text(json.dumps(data))
    if mode == "missing-provider":
        provider = support_root / ("bootstrap-uv.sh" if shell == "bash" else "bootstrap-uv.ps1")
        provider.rename(provider.with_suffix(".unavailable"))
    tools = support._path_bin(tmp_path / "private tools", None)
    if mode != "missing-uv":
        shutil.copy2(uv, tools / uv.name)
    for name in ("python", "python3", "py"):
        poison = tools / (name + ".cmd" if os.name == "nt" else name)
        poison.write_text(
            '@echo off\n> "%AMBIENT_MARKER%" echo called\nexit /b 91\n' if os.name == "nt" else
            '#!/bin/sh\nprintf called > "$AMBIENT_MARKER"\nexit 91\n',
        )
        poison.chmod(0o700)
    if shell == "bash":
        systemctl = tools / "systemctl"
        systemctl.write_text("#!/bin/sh\nexit 1\n")
        systemctl.chmod(0o700)
        if not (tools / "flock").exists():
            # This private fixture has no contender; retain the exact lock-call seam.
            lock = tools / "flock"
            lock.write_text('#!/bin/sh\n[ "$#" = 2 ] && [ "$1" = -n ] && [ "$2" = 8 ]\n')
            lock.chmod(0o700)
        command = [
            host, str(payload / "scripts/install.sh"), "uninstall", "--install-dir", str(root),
            *(["--dry-run"] if mode == "preview" else []),
        ]
    else:
        wrapper = tmp_path / "logger-uninstall.ps1"
        wrapper.write_text(
            "$ErrorActionPreference='Stop'\n"
            "function Get-ScheduledTask { param($TaskName,$ErrorAction) }\n"
            "function Disable-ScheduledTask { throw 'Unexpected host task change' }\n"
            "function Unregister-ScheduledTask { throw 'Unexpected host task removal' }\n"
            f"& {support._quote(payload / 'scripts/install.ps1', shell)} uninstall "
            f"-InstallDir {support._quote(root, shell)} "
            + ("-DryRun\n" if mode == "preview" else "\n")
            + "exit $LASTEXITCODE\n",
        )
        command = [host, "-NoProfile", "-NonInteractive", "-File", str(wrapper)]
    empty_store = tmp_path / "empty-store"
    empty_store.mkdir()
    selected_store = empty_store if mode == "missing-python" else store
    if mode == "internal-bootstrap":
        selected_store = support._internal_store(root, bootstrap, store)
    log = tmp_path / "uv-calls"
    marker = tmp_path / "ambient-ran"
    environment = support._environment(
        root.parent, [tools, Path(host).parent] if os.name == "nt" else [tools],
    )
    environment.update(
        UV_PYTHON_INSTALL_DIR=str(selected_store), UV_CACHE_DIR=str(tmp_path / "uv-cache"),
        UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never",
        UV_PYTHON="unrelated-python", UV_NO_MANAGED_PYTHON="1",
        UV_CONFIG_FILE="missing-relative.toml", VIRTUAL_ENV=str(internal),
        PYTHONHOME="unrelated", PYTHONPATH="unrelated",
        AMBIENT_MARKER=str(marker), CODESPACES_UNINSTALL_UV_LOG=str(log),
        COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC="2",
    )
    before = {
        str(path.relative_to(root)): None if path.is_dir() else path.read_bytes()
        for path in root.rglob("*")
    }
    removal_supported = sys.platform != "darwin"
    removing = mode in ("remove", "remove-versioned")
    unsupported = removing and not removal_supported
    success = mode == "preview" or (removing and removal_supported)
    samples = []
    for _ in range(2 if removing and removal_supported else 1):
        started = time.monotonic()
        result = subprocess.run(
            command, cwd=tmp_path, env=environment, capture_output=True, text=True,
            timeout=30, creationflags=support.FLAGS, check=False,
        )
        samples.append(time.monotonic() - started)
        detail = result.stdout + result.stderr
        assert (result.returncode == 0) == success, detail
        assert not marker.exists(), detail
        if removing and removal_supported:
            assert not internal.exists(), detail
        else:
            assert before == {
                str(path.relative_to(root)): None if path.is_dir() else path.read_bytes()
                for path in root.rglob("*")
            }, detail
        support._retained(root, durable)
        if unsupported:
            assert (
                "requires supported native process inspection" in detail
                or "process inventory is unavailable" in detail
            ), detail
    calls = log.read_text().splitlines() if log.exists() else []
    assert not any("python install" in call or " run " in call for call in calls), calls
    if success or unsupported:
        assert any("python find" in call and "--managed-python" in call
                   and "--no-python-downloads" in call for call in calls), calls
    if mode == "foreign":
        assert "another product" in detail, detail
    record_property("logger_prepared_uninstall", json.dumps({
        "shell": shell, "materialized": materialized, "mode": mode,
        "network": "disabled", "bootstrap_python": "3.11.18", "ambient_calls": 0,
        "uv_calls": calls, "samples_seconds": samples, "removal_supported": removal_supported,
    }, sort_keys=True))
