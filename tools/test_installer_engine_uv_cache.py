"""Tests for same-volume UV_CACHE_DIR clamping in installer-engine construction paths."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
for _lib in ("installer-engine", "versioned-runtime"):
    _path = str(_REPO_ROOT / "libs" / _lib)
    if _path not in sys.path:
        sys.path.insert(0, _path)
from installer_engine_health import (
    application_staging_environment,
    clamp_same_volume_uv_cache,
)


def test_clamp_overrides_cross_drive_uv_cache_to_slot_root_cache() -> None:
    target = r"C:\Users\alice\.copilot-extensions\apps\agent-dispatch\versions\0.26.2\.venv\Scripts\python.exe"
    result = clamp_same_volume_uv_cache(
        {"UV_CACHE_DIR": r"Q:\.tools\uv-cache", "OTHER": "1"},
        target,
        is_windows=True,
        cwd=r"C:\Users\alice",
    )
    assert result["UV_CACHE_DIR"] == r"C:\Users\alice\.copilot-extensions\apps\agent-dispatch\cache\uv"
    assert result["OTHER"] == "1"


def test_clamp_handles_extended_unc_slot_target() -> None:
    slot = r"\\?\UNC\filesrv\team\apps\agent-dispatch\versions\0.26.2"
    result = clamp_same_volume_uv_cache(
        {"UV_CACHE_DIR": r"C:\Users\alice\AppData\Local\uv\cache"},
        slot,
        is_windows=True,
        cwd=r"C:\Users\alice",
    )
    assert result["UV_CACHE_DIR"] == r"\\filesrv\team\apps\agent-dispatch\cache\uv"


def test_clamp_preserves_same_drive_uv_cache() -> None:
    target = r"Q:\.copilot-extensions\apps\agent-dispatch\versions\0.26.2\.venv\Scripts\python.exe"
    env = {"UV_CACHE_DIR": r"Q:\.tools\uv-cache"}
    result = clamp_same_volume_uv_cache(env, target, is_windows=True, cwd=r"C:\Users\alice")
    assert result["UV_CACHE_DIR"] == r"Q:\.tools\uv-cache"


@pytest.mark.parametrize(
    "bad_cache,cwd",
    [
        ("", r"C:\Users\alice"),
        ("   ", r"C:\Users\alice"),
        (r"\\server\share\uv-cache", r"C:\Users\alice"),
        ("//server/share/uv-cache", r"C:\Users\alice"),
        (r"\\?\UNC\server\share\uv-cache", r"C:\Users\alice"),
        (r"relative\uv-cache", r"Q:\src\repo"),
        (r"\.tools\uv-cache", r"Q:\src\repo"),
    ],
)
def test_clamp_rejects_empty_unc_and_cross_drive_relative_caches(bad_cache: str, cwd: str) -> None:
    slot = r"\\?\C:\Users\alice\.copilot-extensions\apps\agent-worktrees\versions\1.46.2"
    result = clamp_same_volume_uv_cache(
        {"UV_CACHE_DIR": bad_cache},
        slot,
        is_windows=True,
        cwd=cwd,
    )
    assert result["UV_CACHE_DIR"] == r"C:\Users\alice\.copilot-extensions\apps\agent-worktrees\cache\uv"


def test_clamp_pops_cross_drive_cache_when_target_not_in_versions_layout() -> None:
    target = r"C:\Temp\standalone-venv\Scripts\python.exe"
    result = clamp_same_volume_uv_cache(
        {"UV_CACHE_DIR": r"Q:\.tools\uv-cache", "KEEP": "yes"},
        target,
        is_windows=True,
        cwd=r"C:\Temp",
    )
    assert "UV_CACHE_DIR" not in result
    assert result["KEEP"] == "yes"


def test_clamp_is_noop_when_unset_or_posix() -> None:
    target = r"C:\Users\alice\.copilot-extensions\apps\agent-bridge\versions\0.21.2"
    assert clamp_same_volume_uv_cache({"A": "1"}, target, is_windows=True) == {"A": "1"}
    posix_env = {"UV_CACHE_DIR": "/mnt/other/uv-cache"}
    assert clamp_same_volume_uv_cache(posix_env, Path("/home/alice/.copilot-extensions"), is_windows=False) == posix_env


def test_application_staging_environment_clamps_cross_drive_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = tmp_path / "app"
    app.mkdir()
    uv = tmp_path / "uv.exe"
    py = tmp_path / "python.exe"
    slot = Path(r"C:\Users\alice\.copilot-extensions\apps\agent-dispatch\versions\0.26.2")
    monkeypatch.setenv("UV_CACHE_DIR", r"Q:\.tools\uv-cache")
    if sys.platform != "win32":
        pytest.skip("Windows-specific volume check inside application_staging_environment")
    env = application_staging_environment(app, uv, py, slot=slot)
    assert env["UV_CACHE_DIR"] == r"C:\Users\alice\.copilot-extensions\apps\agent-dispatch\cache\uv"
