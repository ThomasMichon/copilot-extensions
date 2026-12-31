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
    resolve_uv_working_directory,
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


def test_clamp_is_noop_when_unset_without_fallback() -> None:
    standalone = r"C:\Temp\standalone-venv\Scripts\python.exe"
    assert clamp_same_volume_uv_cache({"A": "1"}, standalone, is_windows=True) == {"A": "1"}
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


def test_application_staging_environment_uses_child_cwd_over_parent_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows-specific volume check inside application_staging_environment")
    app = tmp_path / "app"
    app.mkdir()
    uv = tmp_path / "uv.exe"
    py = tmp_path / "python.exe"
    slot = Path(r"C:\Users\alice\.copilot-extensions\apps\agent-dispatch\versions\0.26.2")
    monkeypatch.setenv("UV_CACHE_DIR", r"local\uv-cache")
    # Even if parent cwd were on another drive, staging runs from C:\, so a
    # relative UV_CACHE_DIR resolves onto C: and must be preserved.
    monkeypatch.setattr("installer_engine_health.os.getcwd", lambda: r"Q:\src\work")
    env = application_staging_environment(app, uv, py, slot=slot, cwd=r"C:\\")
    assert env["UV_CACHE_DIR"] == r"local\uv-cache"


def test_relative_uv_working_dir_resolves_against_plugin_root() -> None:
    plugin_root = r"C:\src\copilot-extensions\plugins\agent-worktrees"
    target = r"C:\Users\alice\.agent-worktrees\versions\1.46.2\Scripts\python.exe"
    env = {"UV_WORKING_DIR": ".", "UV_CACHE_DIR": r"local\uv-cache"}
    retention_cwd = resolve_uv_working_directory(plugin_root, env)
    result = clamp_same_volume_uv_cache(env, target, is_windows=True, cwd=retention_cwd)
    assert result["UV_CACHE_DIR"] == r"local\uv-cache"


def test_clamp_sets_slot_cache_when_windows_uv_cache_unset() -> None:
    slot = r"D:\apps\agent-dispatch\versions\0.26.2"
    result = clamp_same_volume_uv_cache(
        {"LOCALAPPDATA": r"C:\Users\alice\AppData\Local"},
        slot,
        is_windows=True,
        cwd=r"C:\Users\alice",
    )
    assert result["UV_CACHE_DIR"] == r"D:\apps\agent-dispatch\cache\uv"

    # Even when LOCALAPPDATA is on the same drive (or absent), setting the slot's
    # verified same-volume cache overrides any cross-drive uv.toml cache-dir.
    same_drive = clamp_same_volume_uv_cache(
        {"LOCALAPPDATA": r"D:\Users\alice\AppData\Local"},
        slot,
        is_windows=True,
        cwd=r"D:\Users\alice",
    )
    assert same_drive["UV_CACHE_DIR"] == r"D:\apps\agent-dispatch\cache\uv"


def test_clamp_handles_case_insensitive_windows_uv_cache_dir_key() -> None:
    slot = r"C:\Users\alice\.copilot-extensions\apps\agent-bridge\versions\0.22.0"
    result = clamp_same_volume_uv_cache(
        {"uv_cache_dir": r"Q:\.tools\uv-cache"},
        slot,
        is_windows=True,
        cwd=r"C:\Users\alice",
    )
    assert "uv_cache_dir" not in result
    assert result["UV_CACHE_DIR"] == r"C:\Users\alice\.copilot-extensions\apps\agent-bridge\cache\uv"


def test_clamp_overrides_posix_cross_filesystem_and_whitespace_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = "/home/alice/.copilot-extensions/apps/agent-bridge/versions/0.22.0"
    expected = "/home/alice/.copilot-extensions/apps/agent-bridge/cache/uv"

    blank = clamp_same_volume_uv_cache(
        {"UV_CACHE_DIR": "   "}, slot, is_windows=False, cwd="/home/alice",
    )
    assert blank["UV_CACHE_DIR"] == expected

    monkeypatch.setattr(
        "installer_engine_health._target_existing_stat_dev",
        lambda path: 20 if str(path).startswith("/mnt/other") else 10,
    )
    monkeypatch.setattr(
        "installer_engine_health._nearest_existing_stat_dev",
        lambda path: 20 if str(path).startswith("/mnt/other") else 10,
    )
    cross = clamp_same_volume_uv_cache(
        {"UV_CACHE_DIR": "/mnt/other/uv-cache"}, slot, is_windows=False, cwd="/home/alice",
    )
    assert cross["UV_CACHE_DIR"] == expected

    same = clamp_same_volume_uv_cache(
        {"UV_CACHE_DIR": "/home/alice/.cache/uv"}, slot, is_windows=False, cwd="/home/alice",
    )
    assert same["UV_CACHE_DIR"] == "/home/alice/.cache/uv"

    # Unset UV_CACHE_DIR on POSIX when default HOME/.cache/uv is on another filesystem.
    unset_cross = clamp_same_volume_uv_cache(
        {"HOME": "/mnt/other/home"},
        "/tmp/tools-0/bin/python",
        fallback_cache="/tmp/uv-cache",
        is_windows=False,
        cwd="/tmp",
    )
    assert unset_cross["UV_CACHE_DIR"] == "/tmp/uv-cache"

    # Explicit fallback_cache is used for temporary venvs outside a versions/ layout.
    temp_cross = clamp_same_volume_uv_cache(
        {"UV_CACHE_DIR": "/mnt/other/uv-cache"},
        "/tmp/tools-0/bin/python",
        fallback_cache="/tmp/uv-cache",
        is_windows=False,
        cwd="/tmp",
    )
    assert temp_cross["UV_CACHE_DIR"] == "/tmp/uv-cache"


def test_source_build_tool_tree_allows_hardlinks_and_eligibility_accepts_disabled_no_cache(
    tmp_path: Path,
) -> None:
    import os
    import time
    from types import SimpleNamespace
    import installer_source_build as source_build
    from installer_wheel_inputs import WheelError

    cache_file = tmp_path / "cached.py"
    cache_file.write_text("VALUE = 1\n", encoding="utf-8")
    tool_dir = tmp_path / "tools-purelib"
    tool_dir.mkdir()
    linked_tool = tool_dir / "pkg.py"
    os.link(cache_file, linked_tool)
    assert linked_tool.stat().st_nlink > 1

    deadline = time.monotonic() + 30
    tree = source_build._tool_tree(tool_dir, deadline)
    assert "pkg.py" in tree
    with pytest.raises(WheelError):
        source_build._tree(tool_dir, deadline, installed=False)

    # Concurrent hardlink/unlink on the shared cache inode changes st_nlink and
    # POSIX st_ctime_ns while leaving file content and identity intact.
    before = linked_tool.lstat()
    extra_link = tmp_path / "concurrent-link.py"
    os.link(cache_file, extra_link)
    try:
        assert source_build._digest_file(
            linked_tool, before.st_size, deadline, before=before, allow_hardlinks=True,
        ) == tree["pkg.py"][0]
    finally:
        extra_link.unlink()
    assert source_build._digest_file(
        linked_tool, before.st_size, deadline, before=before, allow_hardlinks=True,
    ) == tree["pkg.py"][0]

    uv_cfg = tmp_path / "uv.toml"
    uv_cfg.write_text("", encoding="utf-8")
    ok_inputs = SimpleNamespace(
        packages=(),
        transaction=SimpleNamespace(environment={"UV_NO_CACHE": "0", "UV_CONFIG_FILE": str(uv_cfg)}),
    )
    _manifests, reason = source_build._eligibility(ok_inputs)  # type: ignore[arg-type]
    assert reason is None

    blocked_inputs = SimpleNamespace(
        packages=(),
        transaction=SimpleNamespace(environment={"UV_NO_CACHE": "1", "UV_CONFIG_FILE": str(uv_cfg)}),
    )
    _manifests, blocked_reason = source_build._eligibility(blocked_inputs)  # type: ignore[arg-type]
    assert blocked_reason == "custom-build-environment"


def test_application_staging_environment_neutralizes_no_cache_and_link_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = tmp_path / "app"
    app.mkdir()
    (app / "install.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    uv = tmp_path / ("uv.exe" if sys.platform == "win32" else "uv")
    py = tmp_path / ("python.exe" if sys.platform == "win32" else "python")
    monkeypatch.setenv("UV_NO_CACHE", "1")
    monkeypatch.setenv("UV_LINK_MODE", "copy")
    env = application_staging_environment(app, uv, py, slot=app)
    assert env["UV_NO_CACHE"] == "0"
    assert "UV_LINK_MODE" not in env

