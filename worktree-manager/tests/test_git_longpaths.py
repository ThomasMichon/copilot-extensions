from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from worktree_manager import bootstrap_harness, toolchain_config


@pytest.mark.parametrize("existing", [None, b"[core]\n\tlongpaths = false\n"])
def test_windows_setup_does_not_read_or_write_global_git_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bytes | None,
) -> None:
    config = tmp_path / "global.gitconfig"
    if existing is not None:
        config.write_bytes(existing)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.delenv(toolchain_config.CONFIGURATION_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(toolchain_config, "os", SimpleNamespace(name="nt", environ=os.environ))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("setup called Git"))

    assert toolchain_config.configure_setup(root=tmp_path, apply=True, configuration_only=True) == 0
    assert (config.read_bytes() if config.exists() else None) == existing


def test_managed_checkout_passes_longpaths_per_git_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    target = tmp_path / "checkout"

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "clone" in argv:
            target.mkdir()
        return subprocess.CompletedProcess(argv, 0, str(target), "")

    monkeypatch.setattr(subprocess, "run", run)
    assert bootstrap_harness.acquire_checkout(tmp_path, target, "https://github.com/example/project") == target
    assert len(calls) == 2
    for command, verb in zip(calls, ("clone", "rev-parse")):
        at = command.index("core.longpaths=true")
        assert command[at - 1] == "-c" and at < command.index(verb)
        assert "--global" not in command and "config" not in command
