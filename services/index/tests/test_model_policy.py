"""Standalone model policy reaching the actual installed search composition."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import numpy as np
import pytest

from agent_index_service.composition import (
    NativeRuntimeUnavailable,
    core_environment,
    require_model_policy,
)
from agent_index_service.config import ConfigurationError, HostConfig, parse_config


def _select(config_data: dict[str, Any], tmp_path: Path) -> HostConfig:
    config_data["engine"] = {
        "device": "cuda",
        "prose": {"model": "example/prose", "port": 8423, "query_prefix": "passage: "},
    }
    config_data["query"] = {"mode": "cpu-in-process"}
    return parse_config(config_data, tmp_path / "host.yaml")


def test_distinct_external_index_engines_and_local_cpu_queries(
    config_data: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_index.index_config import IndexConfig
    from agent_index.search.engine import create_search_engine

    config = _select(config_data, tmp_path)
    queries: list[tuple[str, str, str, str]] = []
    stub = ModuleType("agent_index_engine.query_embedder")

    class FixtureInference:
        def __init__(self, profile: Any, *, device: str, config: IndexConfig) -> None:
            self.profile = profile
            self.device = device

        def embed_query(self, query: str) -> np.ndarray[Any, Any]:
            queries.append((
                self.profile.model_id, self.profile.model_name, self.device,
                self.profile.query_prefix + query,
            ))
            return np.array([1.0] + [0.0] * 767, dtype=np.float32)

    setattr(stub, "InProcessQueryEmbedder", FixtureInference)
    monkeypatch.setitem(sys.modules, stub.__name__, stub)
    find_spec = importlib.util.find_spec
    monkeypatch.setenv("AGENT_INDEX_QUERY_DEVICE", "cuda")
    monkeypatch.setenv("AGENT_INDEX_PROSE_MODEL", "ambient/not-selected")
    with core_environment(config):
        with monkeypatch.context() as dependencies:
            dependencies.setattr(importlib.util, "find_spec", lambda name, *args, **kwargs: (
                SimpleNamespace() if name in {"torch", "sentence_transformers"}
                else find_spec(name, *args, **kwargs)
            ))
            require_model_policy(config)
        effective = IndexConfig()
        assert effective.device == "cuda"
        assert [
            (p.engine_mode, p.engine_port, p.table_name) for p in effective.model_profiles.values()
        ] == [("external", 8421, "vectors_code"), ("external", 8423, "vectors_prose")]
        result = create_search_engine(effective).search_detailed("example", mode="vector")
        assert not result.degraded
        assert set(result.used_engines) == {"code", "prose"}
    assert queries == [
        ("code", "jinaai/jina-embeddings-v2-base-code", "cpu", "example"),
        ("prose", "example/prose", "cpu", "passage: example"),
    ]


def test_old_core_refuses_selected_prose_without_fallback(
    config_data: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_index.index_config

    config = _select(config_data, tmp_path)
    monkeypatch.setattr(
        agent_index.index_config, "IndexConfig", lambda: SimpleNamespace(model_profiles={}),
    )
    with core_environment(config), pytest.raises(NativeRuntimeUnavailable, match="prose profile"):
        require_model_policy(config)
    assert not config.home.exists()


def test_prose_cannot_share_the_code_engine_port(
    config_data: dict[str, Any], tmp_path: Path,
) -> None:
    config_data["engine"] = {"prose": {"model": "example/prose", "port": 8421}}
    with pytest.raises(ConfigurationError, match="ports must differ"):
        parse_config(config_data, tmp_path / "host.yaml")
