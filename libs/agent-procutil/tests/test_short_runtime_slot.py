"""A daemon identifies an admitted short slot without replacing its logical version."""

import json
import os
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import cast

import pytest

from agent_procutil import _short_runtime_slot
from agent_procutil._daemon_instance_identity import runtime_slot_paths
from agent_procutil._short_runtime_slot import (
    SHORT_RUNTIME_OWNERSHIP_FILE, _short_runtime_windows_spelling, short_runtime_name,
)


@pytest.mark.parametrize(("ordinary", "extended"), [
    (r"C:\fixture app\versions\~s-example", r"\\?\C:\fixture app\versions\~s-example"),
    (r"\\example\fixture app\versions\~s-example", r"\\?\UNC\example\fixture app\versions\~s-example"),
])
def test_short_slot_compares_extended_and_ordinary_windows_roots(
    ordinary: str, extended: str,
) -> None:
    assert PureWindowsPath(_short_runtime_windows_spelling(ordinary)) == PureWindowsPath(extended)
    assert PureWindowsPath(_short_runtime_windows_spelling(ordinary + "-other")) != PureWindowsPath(extended)


def test_short_slot_ownership_uses_normalized_path_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    version = "1.0"
    slot = tmp_path / "versions" / short_runtime_name(version)
    alternate_spelling = tmp_path / "alternate" / slot.name
    slot.mkdir(parents=True)
    record = {
        "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
        "runtime": {"version": version, "root": str(alternate_spelling)},
    }
    receipt = slot / SHORT_RUNTIME_OWNERSHIP_FILE
    receipt.write_text(json.dumps(record), encoding="utf-8")
    native = _short_runtime_slot._short_runtime_native
    monkeypatch.setattr(
        _short_runtime_slot, "_short_runtime_native",
        lambda path: native(slot if path == alternate_spelling else path),
    )
    assert _short_runtime_slot.read_short_runtime_version(slot) == version
    record["runtime"] = {"version": version, "root": str(tmp_path / "unrelated" / slot.name)}
    receipt.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ValueError, match="does not match"):
        _short_runtime_slot.read_short_runtime_version(slot)


@pytest.mark.parametrize("kind", ["valid", "missing", "foreign", "duplicate"])
def test_short_slot_daemon_identity(tmp_path: Path, kind: str) -> None:
    version = "1.0+source." + "a" * 40 + "." + "b" * 16
    slot = tmp_path / "versions" / short_runtime_name(version)
    slot.mkdir(parents=True)
    if kind != "missing":
        receipt = {
            "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
            "runtime": {"version": version if kind != "foreign" else "1.0", "root": str(slot)},
        }
        (slot / SHORT_RUNTIME_OWNERSHIP_FILE).write_text(json.dumps(receipt), encoding="utf-8")
    if kind == "duplicate":
        (slot.parent / version).mkdir()
    assert runtime_slot_paths(slot / ".venv") == ((version, slot, tmp_path) if kind == "valid" else None)


def test_short_slot_read_allows_different_timestamp_semantics_between_stat_apis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    version = "1.0"
    slot = tmp_path / "versions" / short_runtime_name(version)
    slot.mkdir(parents=True)
    (slot / SHORT_RUNTIME_OWNERSHIP_FILE).write_text(json.dumps({
        "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
        "runtime": {"version": version, "root": str(slot)},
    }), encoding="utf-8")
    fstat = os.fstat

    def handle_stat(fd: int) -> os.stat_result:
        info = fstat(fd)
        fields = {key: getattr(info, key) for key in ("st_dev", "st_ino", "st_mode", "st_size", "st_mtime_ns")}
        return cast(os.stat_result, SimpleNamespace(**fields, st_ctime_ns=info.st_ctime_ns + 1))

    monkeypatch.setattr(os, "fstat", handle_stat)
    assert runtime_slot_paths(slot) == (version, slot, tmp_path)
