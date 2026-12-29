"""Regression tests for ``agent-vault get ... --cache-only`` fast entry (#17695)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def test_main_cache_only_get_skips_cli_import(tmp_path: Path) -> None:
    """``agent-vault get <entry> password --cache-only`` skips importing ``agent_vault.cli``."""
    src = Path(__file__).resolve().parents[1] / "src"
    libs = Path(__file__).resolve().parents[3] / "libs"
    py_path = [str(src)]
    for lib in sorted(libs.iterdir()):
        candidate = lib / "src" if (lib / "src").is_dir() else lib
        if candidate.is_dir():
            py_path.append(str(candidate))
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(py_path),
        "AGENT_VAULT_CACHE": "1",
        "AGENT_VAULT_CACHE_DIR": str(tmp_path / "empty-cache"),
        "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
            "version": 1,
            "kpdb": str(tmp_path / "owner.kdbx"),
            "group": "",
            "vault_name": "",
            "port": 19999,
        }),
    }
    code = (
        "import sys; "
        "sys.argv = ['agent-vault', 'get', 'Identity/PR-attribution', "
        "'password', '--cache-only']; "
        "from agent_vault.__main__ import main; "
        "rc = main(); "
        "assert rc == 1, f'expected cache miss rc=1, got {rc}'; "
        "assert 'agent_vault.cli' not in sys.modules, "
        "'cache-only fast path imported agent_vault.cli'"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "cache_missing" in proc.stderr


def test_main_cache_only_get_rejects_mismatched_pinned_cache_scope(tmp_path: Path) -> None:
    """Direct cache-only reads enforce vault-owned database/home/installation cache scope."""
    src = Path(__file__).resolve().parents[1] / "src"
    libs = Path(__file__).resolve().parents[3] / "libs"
    py_path = [str(src)]
    for lib in sorted(libs.iterdir()):
        candidate = lib / "src" if (lib / "src").is_dir() else lib
        if candidate.is_dir():
            py_path.append(str(candidate))
    vault_home = tmp_path / "vault-home"
    vault_home.mkdir()
    foreign_cache = vault_home / "cache" / "identity" / ("0" * 64)
    foreign_cache.mkdir(parents=True)
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(py_path),
        "AGENT_VAULT_HOME": str(vault_home),
        "AGENT_VAULT_CACHE": "1",
        "AGENT_VAULT_CACHE_DIR": str(foreign_cache),
        "AGENT_VAULT_PINNED_CONTEXT": json.dumps({
            "version": 1,
            "kpdb": str(tmp_path / "owner.kdbx"),
            "group": "",
            "vault_name": "",
            "port": 19999,
        }),
    }
    code = (
        "import sys; "
        "sys.argv = ['agent-vault', 'get', 'Identity/PR-attribution', "
        "'password', '--cache-only']; "
        "from agent_vault.__main__ import main; "
        "rc = main(); "
        "assert rc == 1, f'expected context_invalid rc=1, got {rc}'"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "context_invalid" in proc.stderr


def test_main_cache_only_get_preserves_missing_repository_context_exit_3(
    tmp_path: Path,
) -> None:
    """Unpinned cache-only get handles RepositoryContextRequired with exit 3 and message."""
    src = Path(__file__).resolve().parents[1] / "src"
    libs = Path(__file__).resolve().parents[3] / "libs"
    py_path = [str(src)]
    for lib in sorted(libs.iterdir()):
        candidate = lib / "src" if (lib / "src").is_dir() else lib
        if candidate.is_dir():
            py_path.append(str(candidate))
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(py_path),
    }
    env.pop("AGENT_VAULT_PINNED_CONTEXT", None)
    code = (
        "import sys; "
        "from configuration_context import RepositoryContextRequired; "
        "import agent_vault.credential_reads as cr; "
        "cr.cmd_get = lambda args: (_ for _ in ()).throw(RepositoryContextRequired()); "
        "sys.argv = ['agent-vault', 'get', 'Identity/PR-attribution', "
        "'password', '--cache-only']; "
        "from agent_vault.__main__ import main; "
        "rc = main(); "
        "assert rc == 3, f'expected exit 3, got {rc}'; "
        "assert 'agent_vault.cli' not in sys.modules"
    )
    proc = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stderr.strip() != ""
    assert "Traceback" not in proc.stderr


