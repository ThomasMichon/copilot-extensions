"""Reconciliation recognizes confined, bounded file pairs without touching either side."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import pytest

from worktree_manager import footprint_reconciliation_records as records


def _put(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _migration(home: Path) -> tuple[Path, Path, list[dict[str, Any]], dict[str, Any]]:
    legacy = home / ".fixture"
    selected = home / ".copilot-extensions" / "repos" / "fixture"
    roots = [{"kind": "project", "app": "fixture", "legacy": str(legacy), "new": str(selected)}]
    original = hashlib.sha256(b"original").hexdigest()
    common = {"app": "fixture", "rootKind": "project", "sourceRoot": str(legacy),
              "targetRoot": str(selected), "sha256Before": original, "sha256After": original}
    journal = {"entries": [
        {**common, "kind": "file", "source": str(legacy / "worktrees" / name),
         "target": str(selected / "worktrees" / name)}
        for name in ("tracking.yaml", "conflict.yaml", "deleted.yaml")
    ] + [{**common, "kind": "sqlite", "source": str(legacy / "state.sqlite"),
          "target": str(selected / "state.sqlite")}]}
    return legacy, selected, roots, journal


def test_pairs_distinguish_late_edits_creations_conflicts_and_deletions(tmp_path: Path) -> None:
    legacy, selected, roots, journal = _migration(tmp_path)
    attempt = Path("worktrees") / "launch-attempts" / ("a" * 32) / ("b" * 32 + ".native.json")
    for relative, old_value, new_value in (
        (Path("worktrees/tracking.yaml"), b"legacy edit", b"original"),
        (Path("worktrees/conflict.yaml"), b"legacy edit", b"selected edit"),
        (Path("worktrees/deleted.yaml"), b"legacy edit", None),
        (attempt, b"late attempt record", None),
    ):
        _put(legacy / relative, old_value)
        if new_value is not None:
            _put(selected / relative, new_value)
    _put(legacy / "worktrees" / "launch-attempts" / ("a" * 32) / "arbitrary.json", b"not an attempt")
    _put(legacy / "worktrees.sqlite", b"not a tracking file")

    pairs, unsupported = records.pairs(tmp_path, journal, roots)
    result = {
        pair.legacy.relative_to(legacy): records.pair_state(
            pair, records.read(pair.legacy), records.read(pair.selected),
        )
        for pair in pairs
    }

    assert result == {
        Path("worktrees/tracking.yaml"): "legacy-only",
        Path("worktrees/conflict.yaml"): "both-changed",
        Path("worktrees/deleted.yaml"): "selected-deleted",
        attempt: "legacy-created",
    }
    assert unsupported == ["sqlite-report-only"]
    assert not (selected / attempt).exists()
    assert (selected / "worktrees/conflict.yaml").read_bytes() == b"selected edit"


def test_pairs_refuse_an_unmapped_or_indirect_project_root(tmp_path: Path) -> None:
    legacy, selected, roots, journal = _migration(tmp_path)
    roots[0]["new"] = str(selected.parent / "different-project")
    with pytest.raises(ValueError, match="invalid selected reconciliation root"):
        records.pairs(tmp_path, journal, roots)
    if os.name == "nt":
        return  # The symlink itself may require privilege on the CI account.
    roots[0]["new"] = str(selected)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    legacy.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="indirect reconciliation directory"):
        records.pairs(tmp_path, journal, roots)
