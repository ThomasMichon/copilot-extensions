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
    assert loads == 1

    # Modifying the file invalidates the cache immediately.
    path.write_text("projects:\n  demo:\n    anchor: /tmp/updated\n", encoding="utf-8")
    auth3, data3, findings3 = _config_io._load_yaml_object(path)
    assert auth3 is ScanAuthority.COMPLETE and findings3 == []
    assert data3["projects"]["demo"]["anchor"] == "/tmp/updated"
    assert loads == 2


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
    assert reads == 1

    manifest.write_text('{"name": "renamed-plugin"}\n', encoding="utf-8")
    assert _fs_candidates._manifest_name(tmp_path) == ("renamed-plugin", None, False)
    assert reads == 2
