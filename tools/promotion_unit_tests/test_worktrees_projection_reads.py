"""Actor-free current-read costs and durable projection validation."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "plugins" / "agent-worktrees" / "src" / "agent_worktrees"


@pytest.fixture
def projection(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    name = "promotion_projection_reads"
    package = ModuleType(name)
    package.__path__ = [str(SOURCE)]
    monkeypatch.setitem(sys.modules, name, package)
    paths = [
        ("worktree_identity", ROOT / "libs" / "worktree-identity" / "src"
         / "worktree_identity" / "__init__.py"),
        *[(f"{name}.{child}", SOURCE / f"{child}.py") for child in (
            "worktree_machine_identity", "worktrees_projection_index",
            "worktrees_observation_contract", "worktrees_projection",
        )],
    ]
    for module_name, path in paths:
        spec = importlib.util.spec_from_file_location(module_name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, module_name, module)
        if module_name.startswith(name + "."):
            setattr(package, module_name.rsplit(".", 1)[1], module)
        spec.loader.exec_module(module)
    return sys.modules[name + ".worktrees_projection"]


def rows(at: int) -> list[dict[str, Any]]:
    return [{
        "id": f"worktree-{index}", "state": "wip",
        "closure": {"computed_at": f"2026-01-01T00:00:0{at}Z",
                    "eligibility": {"safe": False}},
        "fact_provenance": {"git": {"quality": "current", "observed_at": at}},
    } for index in range(3)]


@pytest.mark.parametrize("contract_version", [1, 2], ids=["v1", "v2"])
def test_current_reads_reuse_validation_without_aliasing(
    projection: ModuleType, monkeypatch: pytest.MonkeyPatch, contract_version: int,
) -> None:
    store = projection.WorktreesProjection(
        Path("unused.sqlite3"), generation="a" * 32, wire_platform="windows",
    )
    first = store.prepare("project", rows(1), observed_at=1).publication
    store._projects["project"] = first
    current = store.prepare("project", rows(2), observed_at=2).publication
    assert current.rows == first.rows
    assert current.semantic_revisions == first.semantic_revisions
    store._projects["project"] = current
    encoded_rows: list[str] = []
    original = json.dumps

    def counted(value: Any, *args: Any, **kwargs: Any) -> str:
        if isinstance(value, dict) and "id" in value:
            encoded_rows.append(value["id"])
        return original(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", counted)
    result = store.read("project", contract_version=contract_version)
    assert encoded_rows == []
    row = result["worktrees"][0]
    assert row["platform"] == "windows"
    assert result["projection"]["revision"] == 2
    row["closure"]["eligibility"]["safe"] = True
    if contract_version == 1:
        assert row["closure"]["computed_at"] == "2026-01-01T00:00:02Z"
        assert row["fact_provenance"]["git"]["observed_at"] == 2
        row["fact_provenance"]["git"]["observed_at"] = 99
    else:
        assert row["semantic_revision"] == 1
        assert "computed_at" not in row["closure"]
        fact = result["observations"][0]
        assert fact["facts"]["git"]["observed_at"] == 2
        assert fact["derivations"]["closure"]["computed_at"] == "2026-01-01T00:00:02Z"
        fact["facts"]["git"]["observed_at"] = 99
    again = store.read("project", contract_version=contract_version)
    assert again["worktrees"][0]["closure"]["eligibility"]["safe"] is False
    provenance = (
        again["worktrees"][0]["fact_provenance"] if contract_version == 1
        else again["observations"][0]["facts"]
    )
    assert provenance["git"]["observed_at"] == 2
    assert encoded_rows == []


@pytest.mark.parametrize("extra", [
    {"state": []},
    {"closure": {"history": []}},
    {"title": "x" * 4097},
], ids=["field-type", "nested-history", "text-bound"])
def test_default_decoder_retains_durable_validation(
    projection: ModuleType, extra: dict[str, Any],
) -> None:
    payload = json.dumps({"id": "worktree-one", **extra})
    with pytest.raises(projection.ProjectionError):
        projection._decode_row("worktree-one", payload)


def test_prepare_bounds_complete_v2_wire_row(
    projection: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"id": "worktree-one", "state": "wip"}
    _, payload = projection._encode_row(row)
    monkeypatch.setattr(projection, "MAX_ROW_BYTES", len(payload.encode("utf-8")))
    store = projection.WorktreesProjection(Path("unused.sqlite3"), generation="a" * 32)
    with pytest.raises(projection.ProjectionError, match="v2 wire row exceeds byte bound"):
        store.prepare("project", [row], observed_at=1)
    assert store._projects == {}
