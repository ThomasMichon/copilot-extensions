"""Regression tests for stat-validated YAML and plugin-manifest caches in plugin-activation."""

from __future__ import annotations

import os
from pathlib import Path
import time
from typing import Any

import pytest
import yaml

from dropin_registry import ScanAuthority
from plugin_activation import _config_io, _fs_candidates


def test_load_yaml_object_caches_settled_files_and_invalidates_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "projects.yaml"
    path.write_text("projects:\n  demo:\n    anchor: /tmp/demo\n", encoding="utf-8")
    old_ts = time.time() - 10.0
    os.utime(path, (old_ts, old_ts))
    # Advance the clock past ctime so the settled cache path activates cleanly.
    future_ns = time.time_ns() + 10_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: future_ns)

    loads = 0
    orig_load = yaml.load

    def _spy_load(*args: Any, **kwargs: Any) -> Any:
        nonlocal loads
        loads += 1
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(yaml, "load", _spy_load)

    auth1, data1, findings1 = _config_io._load_yaml_object(path)
    assert auth1 is ScanAuthority.COMPLETE and findings1 == []
    assert data1["projects"]["demo"]["anchor"] == "/tmp/demo"
    assert loads == 1

    # Mutating returned dict must not corrupt cached copy.
    data1["projects"]["demo"]["anchor"] = "/mutated"
    auth2, data2, findings2 = _config_io._load_yaml_object(path)
    assert auth2 is ScanAuthority.COMPLETE and findings2 == []
    assert data2["projects"]["demo"]["anchor"] == "/tmp/demo"
    expected_after_second = 1 if _config_io._cache_enabled() else 2
    assert loads == expected_after_second

    # Modifying the file invalidates the cache immediately.
    path.write_text("projects:\n  demo:\n    anchor: /tmp/updated\n", encoding="utf-8")
    auth3, data3, findings3 = _config_io._load_yaml_object(path)
    assert auth3 is ScanAuthority.COMPLETE and findings3 == []
    assert data3["projects"]["demo"]["anchor"] == "/tmp/updated"
    assert loads == expected_after_second + 1


def test_manifest_name_caches_settled_manifest_and_invalidates_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = tmp_path / "plugin.json"
    manifest.write_text('{"name": "demo-plugin"}\n', encoding="utf-8")
    old_ts = time.time() - 10.0
    os.utime(manifest, (old_ts, old_ts))
    future_ns = time.time_ns() + 10_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: future_ns)

    reads = 0
    orig_load = _config_io._load_json_object_with_stat

    def _spy_json(p: Path) -> Any:
        nonlocal reads
        reads += 1
        return orig_load(p)

    monkeypatch.setattr(_fs_candidates, "_load_json_object_with_stat", _spy_json)

    assert _fs_candidates._manifest_name(tmp_path) == ("demo-plugin", None, False)
    assert reads == 1
    assert _fs_candidates._manifest_name(tmp_path) == ("demo-plugin", None, False)
    expected_after_second = 1 if _fs_candidates._cache_enabled() else 2
    assert reads == expected_after_second

    manifest.write_text('{"name": "renamed-plugin"}\n', encoding="utf-8")
    assert _fs_candidates._manifest_name(tmp_path) == ("renamed-plugin", None, False)
    assert reads == expected_after_second + 1


def test_caches_handle_same_size_restored_mtime_rewrites_and_windows_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    yaml_path = tmp_path / "repos.yaml"
    yaml_path.write_text("projects:\n  demo:\n    anchor: /tmp/aaa\n", encoding="utf-8")
    old_ts = time.time() - 10.0
    os.utime(yaml_path, (old_ts, old_ts))

    manifest = tmp_path / "plugin.json"
    manifest.write_text('{"name": "alpha"}\n', encoding="utf-8")
    os.utime(manifest, (old_ts, old_ts))

    # Coarse-timestamp regression: old mtime with fresh ctime must NOT be admitted/served from cache!
    yaml_loads_fresh = 0
    orig_yaml = yaml.load

    def _spy_yaml_fresh(*args: Any, **kwargs: Any) -> Any:
        nonlocal yaml_loads_fresh
        yaml_loads_fresh += 1
        return orig_yaml(*args, **kwargs)

    json_loads_fresh = 0
    orig_json = _config_io._load_json_object_with_stat

    def _spy_json_fresh(p: Path) -> Any:
        nonlocal json_loads_fresh
        json_loads_fresh += 1
        return orig_json(p)

    monkeypatch.setattr(yaml, "load", _spy_yaml_fresh)
    monkeypatch.setattr(_fs_candidates, "_load_json_object_with_stat", _spy_json_fresh)

    _config_io._load_yaml_object(yaml_path)
    _config_io._load_yaml_object(yaml_path)
    assert yaml_loads_fresh == 2
    assert _fs_candidates._manifest_name(tmp_path) == ("alpha", None, False)
    assert _fs_candidates._manifest_name(tmp_path) == ("alpha", None, False)
    assert json_loads_fresh == 2

    # Advance past ctime settle window, warm caches, then perform same-size rewrites with restored mtime.
    future_ns = time.time_ns() + 10_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: future_ns)

    auth1, d1, _ = _config_io._load_yaml_object(yaml_path)
    assert auth1 is ScanAuthority.COMPLETE and d1["projects"]["demo"]["anchor"] == "/tmp/aaa"
    assert _fs_candidates._manifest_name(tmp_path) == ("alpha", None, False)

    yaml_path.write_text("projects:\n  demo:\n    anchor: /tmp/bbb\n", encoding="utf-8")
    os.utime(yaml_path, (old_ts, old_ts))
    manifest.write_text('{"name": "bravo"}\n', encoding="utf-8")
    os.utime(manifest, (old_ts, old_ts))

    auth2, d2, _ = _config_io._load_yaml_object(yaml_path)
    assert auth2 is ScanAuthority.COMPLETE and d2["projects"]["demo"]["anchor"] == "/tmp/bbb"
    assert _fs_candidates._manifest_name(tmp_path) == ("bravo", None, False)

    # When caching is disabled (Windows path), repeated reads always hit disk.
    monkeypatch.setattr(_config_io, "_cache_enabled", lambda: False)
    monkeypatch.setattr(_fs_candidates, "_cache_enabled", lambda: False)

    before_yaml = yaml_loads_fresh
    before_json = json_loads_fresh
    _config_io._load_yaml_object(yaml_path)
    _config_io._load_yaml_object(yaml_path)
    assert yaml_loads_fresh == before_yaml + 2

    assert _fs_candidates._manifest_name(tmp_path) == ("bravo", None, False)
    assert _fs_candidates._manifest_name(tmp_path) == ("bravo", None, False)
    assert json_loads_fresh == before_json + 2


def test_manifest_name_refuses_cache_admission_across_directory_replacement_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()
    orig_manifest = plugin_dir / "plugin.json"
    orig_manifest.write_text('{"name": "original-plugin"}\n', encoding="utf-8")

    replacement_dir = tmp_path / "replacement"
    replacement_dir.mkdir()
    repl_manifest = replacement_dir / "plugin.json"
    repl_manifest.write_text('{"name": "replaced-plugin"}\n', encoding="utf-8")

    old_ts = time.time() - 10.0
    os.utime(orig_manifest, (old_ts, old_ts))
    os.utime(repl_manifest, (old_ts, old_ts))
    future_ns = time.time_ns() + 10_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: future_ns)

    orig_loader = _config_io._load_json_object_with_stat
    backup_dir = tmp_path / "backup"
    swapped = False

    def _swap_and_restore(p: Path) -> Any:
        nonlocal swapped
        if not swapped:
            swapped = True
            plugin_dir.rename(backup_dir)
            replacement_dir.rename(plugin_dir)
            try:
                return orig_loader(p)
            finally:
                plugin_dir.rename(replacement_dir)
                backup_dir.rename(plugin_dir)
        return orig_loader(p)

    monkeypatch.setattr(_fs_candidates, "_load_json_object_with_stat", _swap_and_restore)

    # First read saw the replacement file during the swap; admission must be refused
    # because the opened handle's fstat does not match the initial lstat!
    assert _fs_candidates._manifest_name(plugin_dir) == ("replaced-plugin", None, False)
    # Subsequent read of the restored original directory must NOT return the cached replacement name!
    assert _fs_candidates._manifest_name(plugin_dir) == ("original-plugin", None, False)


def test_reader_paused_across_settle_deadline_does_not_admit_cache_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    yaml_path = tmp_path / "paused.yaml"
    yaml_path.write_text("projects:\n  demo:\n    anchor: /tmp/v1\n", encoding="utf-8")
    manifest = tmp_path / "plugin.json"
    manifest.write_text('{"name": "paused-v1"}\n', encoding="utf-8")

    # Pre-read clock is unsettled (0 ns past ctime); any post-read clock call crosses +10 s!
    st_yaml = yaml_path.stat()
    st_manifest = manifest.stat()
    unsettled_ns = max(st_yaml.st_mtime_ns, st_yaml.st_ctime_ns, st_manifest.st_mtime_ns, st_manifest.st_ctime_ns)
    settled_ns = unsettled_ns + 10_000_000_000

    ticks = iter([unsettled_ns, settled_ns, settled_ns, settled_ns])
    monkeypatch.setattr(time, "time_ns", lambda: next(ticks))

    yaml_loads = 0
    orig_yaml = yaml.load

    def _spy_yaml(*args: Any, **kwargs: Any) -> Any:
        nonlocal yaml_loads
        yaml_loads += 1
        return orig_yaml(*args, **kwargs)

    monkeypatch.setattr(yaml, "load", _spy_yaml)
    _config_io._load_yaml_object(yaml_path)
    _config_io._load_yaml_object(yaml_path)
    assert yaml_loads == 2

    ticks_m = iter([unsettled_ns, settled_ns, settled_ns, settled_ns])
    monkeypatch.setattr(time, "time_ns", lambda: next(ticks_m))
    json_loads = 0
    orig_json = _config_io._load_json_object_with_stat

    def _spy_json(p: Path) -> Any:
        nonlocal json_loads
        json_loads += 1
        return orig_json(p)

    monkeypatch.setattr(_fs_candidates, "_load_json_object_with_stat", _spy_json)
    assert _fs_candidates._manifest_name(tmp_path) == ("paused-v1", None, False)
    assert _fs_candidates._manifest_name(tmp_path) == ("paused-v1", None, False)
    assert json_loads == 2


def test_load_json_object_caches_settled_files_and_invalidates_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "settings.json"
    path.write_text('{"enabledPlugins": {"demo@mp": true}}\n', encoding="utf-8")
    real_time_ns = time.time_ns
    future_ns = real_time_ns() + 10_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: future_ns)

    from plugin_activation import state as _state

    reads = 0
    orig_read = _state.read_json_object_with_stat

    def _spy_read(p: Path) -> Any:
        nonlocal reads
        reads += 1
        return orig_read(p)

    monkeypatch.setattr(_config_io, "read_json_object_with_stat", _spy_read)
    auth1, data1, findings1, st1 = _config_io._load_json_object_with_stat(path)
    assert auth1 is ScanAuthority.COMPLETE and findings1 == [] and st1 is not None
    assert data1["enabledPlugins"]["demo@mp"] is True
    assert reads == 1

    # Mutating returned dict must not corrupt cached copy.
    data1["enabledPlugins"]["demo@mp"] = False
    auth2, data2, findings2, st2 = _config_io._load_json_object_with_stat(path)
    assert auth2 is ScanAuthority.COMPLETE and findings2 == [] and st2 is not None
    assert data2["enabledPlugins"]["demo@mp"] is True
    if os.name != "nt":
        assert reads == 1

    # Updating or deleting the file invalidates cache immediately.
    path.write_text('{"enabledPlugins": {"demo@mp": false}}\n', encoding="utf-8")
    future_ns = real_time_ns() + 20_000_000_000
    auth3, data3, findings3, _st3 = _config_io._load_json_object_with_stat(path)
    assert auth3 is ScanAuthority.COMPLETE and findings3 == []
    assert data3["enabledPlugins"]["demo@mp"] is False

    path.unlink()
    auth4, data4, findings4, st4 = _config_io._load_json_object_with_stat(path)
    assert auth4 is ScanAuthority.ABSENT and data4 == {} and findings4 == [] and st4 is None


def test_load_json_object_bypasses_deeply_nested_json_without_recursion_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "deep-settings.json"
    deep_arrays = ("[" * 600) + ("]" * 600)
    path.write_text(
        f'{{"enabledPlugins": {{"demo@mp": true}}, "extra": {deep_arrays}}}\n',
        encoding="utf-8",
    )
    future_ns = time.time_ns() + 10_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: future_ns)

    auth1, data1, findings1, _st1 = _config_io._load_json_object_with_stat(path)
    auth2, data2, findings2, _st2 = _config_io._load_json_object_with_stat(path)
    assert auth1 is ScanAuthority.COMPLETE and findings1 == []
    assert auth2 is ScanAuthority.COMPLETE and findings2 == []
    assert data1["enabledPlugins"]["demo@mp"] is True
    assert data2["enabledPlugins"]["demo@mp"] is True


