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

    reads = 0
    orig_load = _config_io._load_json_object

    def _spy_json(p: Path) -> Any:
        nonlocal reads
        reads += 1
        return orig_load(p)

    monkeypatch.setattr(_fs_candidates, "_load_json_object", _spy_json)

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

    # Warm POSIX caches, then perform same-size rewrites with restored mtime.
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

    yaml_loads = 0
    orig_yaml = yaml.load

    def _spy_yaml(*args: Any, **kwargs: Any) -> Any:
        nonlocal yaml_loads
        yaml_loads += 1
        return orig_yaml(*args, **kwargs)

    json_loads = 0
    orig_json = _config_io._load_json_object

    def _spy_json(p: Path) -> Any:
        nonlocal json_loads
        json_loads += 1
        return orig_json(p)

    monkeypatch.setattr(yaml, "load", _spy_yaml)
    monkeypatch.setattr(_fs_candidates, "_load_json_object", _spy_json)

    _config_io._load_yaml_object(yaml_path)
    _config_io._load_yaml_object(yaml_path)
    assert yaml_loads == 2

    assert _fs_candidates._manifest_name(tmp_path) == ("bravo", None, False)
    assert _fs_candidates._manifest_name(tmp_path) == ("bravo", None, False)
    assert json_loads == 2
