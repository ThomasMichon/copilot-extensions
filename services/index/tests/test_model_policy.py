"""Standalone model policy reaching the actual installed search composition."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import numpy as np
import pytest
from agent_procutil import no_window_kwargs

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
    monkeypatch.setenv("AGENT_INDEX_QUERY_DEVICE", "cuda")
    monkeypatch.setenv("AGENT_INDEX_PROSE_MODEL", "ambient/not-selected")
    with core_environment(config):
        with monkeypatch.context() as dependencies:
            for name in ("torch", "sentence_transformers"):
                dependencies.setitem(sys.modules, name, ModuleType(name))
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


def test_cpu_query_refuses_discoverable_but_broken_inference_import(
    config_data: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_data["query"] = {"mode": "cpu-in-process"}
    config = parse_config(config_data, tmp_path / "host.yaml")
    (tmp_path / "sentence_transformers.py").write_text(
        "import missing_standalone_inference_fixture\n", encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setitem(sys.modules, "torch", ModuleType("torch"))
    assert importlib.util.find_spec("sentence_transformers") is not None
    with core_environment(config), pytest.raises(NativeRuntimeUnavailable, match="require importable") as failure:
        require_model_policy(config)
    assert isinstance(failure.value.__cause__, ModuleNotFoundError)
    assert failure.value.__cause__.name == "missing_standalone_inference_fixture"
    assert not config.home.exists()


def test_ambient_subprocess_mode_cannot_launch_a_prose_engine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_index.index_config import IndexConfig

    monkeypatch.setenv("AGENT_INDEX_ENGINE_MODE", "subprocess")
    monkeypatch.setenv("AGENT_INDEX_PROSE_MODEL", "example/prose")
    profiles = IndexConfig().model_profiles
    assert profiles["code"].engine_mode == "subprocess"
    assert profiles["prose"].engine_mode == "external"


@pytest.mark.parametrize(("port", "listener", "error"), [
    (8421, 0, "code and prose"),
    (8422, 8422, "prose engine and listener"),
])
def test_prose_port_cannot_collide(
    config_data: dict[str, Any], tmp_path: Path, port: int, listener: int, error: str,
) -> None:
    config_data["listener"] = {"port": listener}
    config_data["engine"] = {"prose": {"model": "example/prose", "port": port}}
    with pytest.raises(ConfigurationError, match=error):
        parse_config(config_data, tmp_path / "host.yaml")


def test_deploy_refuses_pythonpath_only_query_runtime(
    config_data: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_index_service import composition
    from agent_index_service.__main__ import main

    config_data["query"] = {"mode": "cpu-in-process"}
    path = tmp_path / "host.yaml"
    path.write_text(json.dumps(config_data), encoding="utf-8")
    ambient = tmp_path / "ambient"
    engine = ambient / "agent_index_engine"
    engine.mkdir(parents=True)
    (engine / "__init__.py").write_text("", encoding="utf-8")
    (engine / "query_embedder.py").write_text("InProcessQueryEmbedder = object\n", encoding="utf-8")
    for package in ("torch", "sentence_transformers"):
        (ambient / f"{package}.py").write_text("", encoding="utf-8")
    monkeypatch.syspath_prepend(str(ambient))
    monkeypatch.setenv("PYTHONPATH", str(ambient))
    imports = "import torch, sentence_transformers, agent_index_engine.query_embedder"
    assert subprocess.run(
        [sys.executable, "-c", imports], capture_output=True, timeout=15, **no_window_kwargs(),
    ).returncode == 0
    monkeypatch.setattr(composition, "load_core", lambda **_: SimpleNamespace(
        cmd_deploy=lambda _: pytest.fail("deployment ran before isolated CPU admission"),
    ))
    assert main(["deploy", "--config", str(path)]) == 2
    assert "PYTHONPATH-only dependencies are not supported" in capsys.readouterr().err
    assert not Path(config_data["home"]).exists()
