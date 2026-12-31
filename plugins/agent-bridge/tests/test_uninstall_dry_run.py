"""Actual Bridge dry-run/purge callers retain all bytes with prepared bootstrap."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
_path = ROOT / "plugins/agent-codespaces/tests/native_uninstall/test_external_uninstall_interpreter.py"
_spec = importlib.util.spec_from_file_location("_bridge_dry_run_support", _path)
assert _spec is not None and _spec.loader is not None
support = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = support
_spec.loader.exec_module(support)
prepared_uninstall_python = support.prepared_uninstall_python


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
def test_dry_run_purge_preserves_everything(
    tmp_path: Path, shell: str, materialized: bool,
    prepared_uninstall_python: tuple[Path, Path, Path],
) -> None:
    support._host(shell)
    uv, _, store = prepared_uninstall_python
    payload, root, internal, _ = support._case(tmp_path, "agent-bridge", "versions")
    root.chmod(0o700)
    support._prepared_payload(payload, materialized, shell)
    tools = support._path_bin(tmp_path / "private tools", None)
    shutil.copy2(uv, tools / uv.name)
    env = support._environment(root.parent, [tools])
    env.update(
        UV_PYTHON_INSTALL_DIR=str(store), UV_OFFLINE="1", UV_PYTHON_DOWNLOADS="never",
        COPILOT_PLUGIN_INSTALL_LOCK_TIMEOUT_SEC="2",
        CODESPACES_UNINSTALL_UV_LOG=str(tmp_path / "uv-calls"),
    )
    before = {str(path): path.read_bytes() for path in root.rglob("*") if path.is_file()}
    command = support._install_command(tmp_path, payload, root, shell, dry_run=True)
    command.append("--purge" if shell == "bash" else "-Purge")
    proc = subprocess.run(
        command, capture_output=True, text=True, env=env, cwd=tmp_path, timeout=30,
        creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)), check=False,
    )
    if sys.platform == "darwin":
        assert proc.returncode != 0
        assert "Kernel-bound native STOP requires Linux /proc and pidfds" in proc.stdout + proc.stderr
    else:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "would purge" in proc.stdout.lower()
    assert "dry run" in proc.stdout.lower()
    assert internal.is_dir()
    assert {str(path): path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    calls = (tmp_path / "uv-calls").read_text().splitlines()
    assert not any("python install" in call or " run " in call for call in calls)
