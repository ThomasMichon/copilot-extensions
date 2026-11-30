"""Actor-free capability, response and optional-metadata contract controls."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "plugins/agent-index/src/agent_index"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SOURCE / (name + ".py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_query_support_requires_the_actual_supported_contract() -> None:
    contract = _load("hosted_query_contract")
    current = contract.hosted_query_contract()
    contract.require_hosted_query_v1({"query_contract": current})
    contract.require_hosted_query_v1(
        {"query_contract": {**current, "versions": [1, 2]}}
    )
    for unsupported in (
        None,
        {},
        {**current, "schema": "other"},
        *(
            {**current, "versions": value}
            for value in (None, [], [True], ["1"], [1.0], [0, 1], [2])
        ),
    ):
        with pytest.raises(RuntimeError, match="does not support hosted query v1"):
            contract.require_hosted_query_v1({"query_contract": unsupported})


def test_query_responses_cannot_hide_missing_semantics_or_unavailability() -> None:
    contract = _load("hosted_query_contract")
    reply = {"query_contract_version": 1, "available": True, "hits": [{"metadata": {}}]}
    contract.validate_hosted_query_response(reply, include_metadata=True)
    contract.validate_hosted_query_response(
        {**reply, "hits": [{}]},
        include_metadata=False,
    )
    changes: tuple[dict[str, Any], ...] = (
        {"query_contract_version": True},
        {"query_contract_version": "1"},
        {"query_contract_version": 2},
        {"available": "true"},
        {"hits": None},
        {"hits": [None]},
        {"hits": [{}]},
        {"available": False, "hits": []},
        {"available": False, "hits": [], "error": ""},
        {"available": False, "error": "backend unavailable"},
    )
    for changed in changes:
        with pytest.raises(RuntimeError, match="invalid hosted query v1 response"):
            contract.validate_hosted_query_response(
                {**reply, **changed},
                include_metadata=True,
            )
    contract.validate_hosted_query_response(
        {**reply, "available": False, "hits": [], "error": "backend unavailable"},
        include_metadata=True,
    )


def test_metadata_is_opt_in_and_never_fabricated() -> None:
    surface = _load("query_surface")
    metadata = {"labels": ["triage,ready"], "state": "open"}
    for hit in ({"metadata": metadata}, SimpleNamespace(metadata=metadata)):
        assert "metadata" not in surface.hit_to_dict(hit)
        converted = surface.hit_to_dict(hit, include_metadata=True)
        assert converted["metadata"] == metadata
        assert converted["metadata"] is not metadata
    for missing in ({}, SimpleNamespace(), {"metadata": None}):
        assert "metadata" not in surface.hit_to_dict(missing)
        with pytest.raises(TypeError, match="metadata must be an object"):
            surface.hit_to_dict(missing, include_metadata=True)
