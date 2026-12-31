"""Regression tests for scratch cleanup retries and timeout env-var hint (#2418)."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from worktree_manager import engine_origin
from worktree_manager.engine_acquisition_budget import TIMEOUT_ENV


class _FlakyScratch:
    def __init__(self, path: Path, failures: list[OSError]) -> None:
        self.name = str(path)
        self._failures = list(failures)
        self.attempts = 0
        self.detached = False
        self._finalizer = SimpleNamespace(detach=self._detach)

    def _detach(self) -> None:
        self.detached = True

    def cleanup(self) -> None:
        self.attempts += 1
        if self._failures:
            raise self._failures.pop(0)


def test_cleanup_scratch_retries_transient_permission_error_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(engine_origin, "sleep", lambda seconds: sleeps.append(seconds))
    scratch = _FlakyScratch(
        tmp_path,
        [PermissionError("sharing violation 1"), PermissionError("sharing violation 2")],
    )

    engine_origin._cleanup_scratch(scratch, active_error=False)  # type: ignore[arg-type]

    assert scratch.attempts == 3
    assert len(sleeps) == 2
    assert scratch.detached is False


def test_cleanup_scratch_preserves_inflight_error_when_lock_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(engine_origin, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(engine_origin, "_SCRATCH_CLEANUP_ATTEMPTS", 3)
    scratch = _FlakyScratch(
        tmp_path,
        [
            PermissionError("lock 1"),
            PermissionError("lock 2"),
            PermissionError("lock 3"),
        ],
    )

    # With an in-flight TimeoutExpired, cleanup must not overwrite it with WinError 32.
    engine_origin._cleanup_scratch(scratch, active_error=True)  # type: ignore[arg-type]

    assert scratch.attempts == 3
    assert len(sleeps) == 2
    assert scratch.detached is True


def test_cleanup_scratch_raises_after_retries_when_no_inflight_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine_origin, "sleep", lambda _seconds: None)
    monkeypatch.setattr(engine_origin, "_SCRATCH_CLEANUP_ATTEMPTS", 2)
    scratch = _FlakyScratch(
        tmp_path,
        [PermissionError("still locked 1"), PermissionError("still locked 2")],
    )

    with pytest.raises(PermissionError, match="still locked 2"):
        engine_origin._cleanup_scratch(scratch, active_error=False)  # type: ignore[arg-type]
    assert scratch.attempts == 2


def test_refresh_timeout_preserves_timeout_over_scratch_winerror32_and_names_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    copilot_home = tmp_path / "copilot"
    payload = copilot_home / "installed-plugins" / "m" / "p"
    payload.mkdir(parents=True)
    origin = engine_origin.RegisteredOrigin(
        source="p@m",
        copilot_home=copilot_home,
        payload=payload,
        definition={},
        provenance={
            "sourceFingerprint": "fp-1",
            "marketplaceId": "m",
            "pluginId": "p",
            "source": "p@m",
            "payloadRoot": str(payload),
        },
    )
    scratch = _FlakyScratch(
        tmp_path / "engine-origin-fake",
        [PermissionError("[WinError 32] locked"), PermissionError("[WinError 32] locked")],
    )

    monkeypatch.setattr(engine_origin, "_SCRATCH_CLEANUP_ATTEMPTS", 2)
    monkeypatch.setattr(engine_origin, "sleep", lambda _seconds: None)
    monkeypatch.setattr(engine_origin, "select_registered_origin", lambda *_a, **_kw: origin)
    monkeypatch.setattr(engine_origin, "_registrations", lambda _home: {})
    monkeypatch.setattr(engine_origin, "_ledger", lambda *_args: {"version": "1.0.0"})
    monkeypatch.setattr(engine_origin, "execution_environment", lambda env, _cwd: dict(env))
    monkeypatch.setattr(engine_origin, "plugin_management_environment", lambda _d, env, _cwd, **_kw: dict(env))
    monkeypatch.setattr(engine_origin, "inventory_paths", lambda _cwd, _env: (copilot_home, tmp_path / "cache"))
    monkeypatch.setattr(engine_origin, "execution_executable", lambda exe, _env, _cwd: exe)
    monkeypatch.setattr(tempfile, "TemporaryDirectory", lambda **_kw: scratch)

    def _timeout(argv: list[str], _env: dict[str, str], _cwd: Path, *, timeout: float) -> Any:
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(engine_origin, "_native_acquisition", _timeout)

    with pytest.raises(RuntimeError) as caught:
        engine_origin.refresh_registered_origin(
            SimpleNamespace(),
            origin,
            environment={},
            copilot_command=("copilot",),
        )

    assert isinstance(caught.value.__cause__, subprocess.TimeoutExpired)
    assert "Native acquisition timed out after" in str(caught.value)
    assert TIMEOUT_ENV in str(caught.value)
    assert scratch.detached is True
