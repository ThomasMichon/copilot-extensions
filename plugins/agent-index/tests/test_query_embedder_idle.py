"""Focused tests for lazy loading and idle auto-unload in InProcessQueryEmbedder."""

from __future__ import annotations

import importlib.util
import sys
import threading
import types
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from agent_index.index_config import ModelProfile

_SERVER_SRC = Path(__file__).resolve().parents[1] / "server" / "src"
if str(_SERVER_SRC) not in sys.path:
    sys.path.insert(0, str(_SERVER_SRC))

_SPEC = importlib.util.spec_from_file_location(
    "agent_index_engine.query_embedder",
    _SERVER_SRC / "agent_index_engine" / "query_embedder.py",
)
assert _SPEC is not None and _SPEC.loader is not None
if "agent_index_engine" not in sys.modules:
    _pkg = types.ModuleType("agent_index_engine")
    _pkg.__path__ = [str(_SERVER_SRC / "agent_index_engine")]
    sys.modules["agent_index_engine"] = _pkg
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules["agent_index_engine.query_embedder"] = _MOD
_SPEC.loader.exec_module(_MOD)
InProcessQueryEmbedder = _MOD.InProcessQueryEmbedder


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakePipeline:
    def __init__(
        self,
        *,
        on_embed: Any = None,
    ) -> None:
        self._model_name = "fake/model"
        self.is_loaded = False
        self.warm_calls = 0
        self.unload_calls = 0
        self.embed_inputs: list[str] = []
        self._on_embed = on_embed

    def warm_up(self) -> None:
        self.warm_calls += 1
        self.is_loaded = True

    def unload(self) -> None:
        if self.is_loaded:
            self.unload_calls += 1
            self.is_loaded = False

    def embed_query(self, text: str) -> np.ndarray[Any, Any]:
        if self._on_embed is not None:
            self._on_embed()
        if not self.is_loaded:
            self.warm_up()
        self.embed_inputs.append(text)
        return np.ones(4, dtype=np.float32)

    def embed_texts(self, texts: list[str]) -> np.ndarray[Any, Any]:
        if not self.is_loaded:
            self.warm_up()
        self.embed_inputs.extend(texts)
        return np.ones((len(texts), 4), dtype=np.float32)


def _profile() -> ModelProfile:
    return ModelProfile(
        model_id="prose",
        model_name="fake/model",
        dim=4,
        engine_host="127.0.0.1",
        engine_port=8422,
        table_name="vectors_prose",
        query_prefix="query: ",
    )


def _make_embedder(
    *,
    idle_timeout_s: float | None = 60.0,
    cpu_threads: int | None = None,
    on_embed: Any = None,
) -> tuple[Any, _FakePipeline, _FakeClock]:
    clock = _FakeClock()
    embedder = InProcessQueryEmbedder(
        _profile(),
        device="cpu",
        idle_timeout_s=idle_timeout_s,
        cpu_threads=cpu_threads,
        clock=clock,
    )
    fake = _FakePipeline(on_embed=on_embed)
    embedder._pipeline = fake
    return embedder, fake, clock


def test_lazy_load_idle_unload_and_transparent_reload() -> None:
    embedder, fake, clock = _make_embedder(idle_timeout_s=60.0)
    assert not embedder.is_ready()
    assert embedder.last_used_at is None
    assert not embedder.unload_if_idle()

    vec = embedder.embed_query("hello")
    assert vec.shape == (4,)
    assert fake.warm_calls == 1
    assert fake.embed_inputs == ["query: hello"]
    assert embedder.is_ready()
    assert embedder.last_used_at == 100.0

    clock.advance(59.9)
    assert not embedder.unload_if_idle()
    assert embedder.is_ready()

    clock.advance(0.1)
    assert embedder.unload_if_idle()
    assert not embedder.is_ready()
    assert fake.unload_calls == 1
    assert embedder.last_used_at is None
    assert not embedder.unload_if_idle()

    # Subsequent query transparently reloads the model.
    clock.advance(5.0)
    vec2 = embedder.embed_query("again")
    assert vec2.shape == (4,)
    assert fake.warm_calls == 2
    assert embedder.is_ready()
    assert embedder.last_used_at == 165.0


def test_unload_if_idle_never_unloads_during_in_flight_embed() -> None:
    entered = threading.Event()
    release = threading.Event()

    def _block() -> None:
        entered.set()
        release.wait(timeout=5.0)

    embedder, fake, clock = _make_embedder(idle_timeout_s=10.0, on_embed=_block)
    result: list[np.ndarray[Any, Any]] = []
    worker = threading.Thread(target=lambda: result.append(embedder.embed_query("slow")))
    worker.start()
    assert entered.wait(timeout=5.0)

    clock.advance(1000.0)
    assert not embedder.unload_if_idle()
    assert embedder.spindown()["status"] == "busy"
    assert fake.unload_calls == 0

    release.set()
    worker.join(timeout=5.0)
    assert len(result) == 1
    assert embedder.last_used_at == 1100.0

    # Idle timer counts from completion, not start.
    assert not embedder.unload_if_idle()
    clock.advance(10.0)
    assert embedder.unload_if_idle()
    assert fake.unload_calls == 1


@pytest.mark.parametrize("timeout", [None, 0.0])
def test_disabled_idle_timeout_never_auto_unloads(timeout: float | None) -> None:
    embedder, fake, clock = _make_embedder(idle_timeout_s=timeout)
    embedder.warm_up()
    clock.advance(10_000.0)
    assert not embedder.unload_if_idle()
    assert embedder.is_ready()
    assert fake.unload_calls == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"idle_timeout_s": -1.0},
        {"idle_timeout_s": float("nan")},
        {"idle_timeout_s": float("inf")},
        {"idle_timeout_s": True},
        {"cpu_threads": 0},
        {"cpu_threads": -2},
        {"cpu_threads": True},
    ],
)
def test_invalid_idle_or_thread_options_fail_fast(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        InProcessQueryEmbedder(_profile(), **kwargs)


def test_embed_texts_empty_rejects_without_loading_cold_model() -> None:
    embedder, fake, _clock = _make_embedder(idle_timeout_s=60.0)
    with pytest.raises(ValueError, match="empty"):
        embedder.embed_texts([])
    assert fake.warm_calls == 0
    assert not embedder.is_ready()
    assert embedder.last_used_at is None
