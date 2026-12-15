"""In-process CPU query embedder.

The search/read path embeds queries *in-process on the CPU* instead of calling
the GPU engine subprocess over HTTP. This keeps search responsive and fully
decoupled from the GPU: a query is one short forward pass (sub-second on CPU),
and search never blocks on a cold or idled-out engine, never returns a
``spinning_up`` placeholder, and works even while the GPU is busy indexing or
spun down entirely.

The GPU embedding engine is thereby reserved for *indexing* (bulk-embedding
thousands of chunks, where batch throughput matters), which already spins the
engine up per run and tears it down afterwards to free VRAM.

``InProcessQueryEmbedder`` mirrors the read+lifecycle surface of
``agent_index.engine.client.EngineClient`` so it is a drop-in replacement in the search
path (``embed_query`` / ``embed_texts`` / ``dimension`` plus the
``is_ready`` / ``spinup`` / ``spindown`` / ``health`` / ``close`` lifecycle the
server endpoints poke at). Lifecycle calls operate on the local CPU model rather
than a remote subprocess.

This class needs the full torch/sentence-transformers stack (via
``EmbeddingPipeline``), so it lives in ``agent-index-engine`` rather than the
light ``agent-index`` package -- it is only reachable when the operator opts
into ``AGENT_INDEX_SEARCH_IN_PROCESS=1`` on a single-venv install that has this
package installed alongside the service (see
``agent_index.search.engine.create_search_engine``).
"""

from __future__ import annotations

import gc
import logging
import math
import threading
import time
from typing import TYPE_CHECKING, Any

from agent_index_engine.pipeline import EmbeddingPipeline

if TYPE_CHECKING:
    from collections.abc import Callable

    import numpy as np
    from agent_index.index_config import IndexConfig, ModelProfile

logger = logging.getLogger(__name__)


class InProcessQueryEmbedder:
    """CPU, in-process query embedder for a single model profile.

    Drop-in for ``EngineClient`` on the search path. Applies the profile's
    ``query_prefix`` (e.g. BGE's retrieval prompt) before embedding, exactly as
    ``EngineClient.embed_query`` does, so query vectors match the indexed space.

    Supports on-demand lazy loading and bounded idle auto-unload via
    ``idle_timeout_s`` and ``unload_if_idle()`` so infrequently queried servers
    do not hold multi-gigabyte CPU model weights resident 24/7.
    """

    def __init__(
        self,
        profile: ModelProfile,
        *,
        device: str = "cpu",
        config: IndexConfig | None = None,
        idle_timeout_s: float | None = None,
        cpu_threads: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if idle_timeout_s is not None:
            if (
                isinstance(idle_timeout_s, bool)
                or not isinstance(idle_timeout_s, (int, float))
                or not math.isfinite(idle_timeout_s)
                or idle_timeout_s < 0.0
            ):
                raise ValueError("idle_timeout_s must be a finite nonnegative number or None")
        if cpu_threads is not None:
            if (
                isinstance(cpu_threads, bool)
                or not isinstance(cpu_threads, int)
                or cpu_threads < 1
            ):
                raise ValueError("cpu_threads must be a positive integer or None")
        self.model_id = profile.model_id
        self._query_prefix = profile.query_prefix
        self._dim = profile.dim
        self._device = device
        self._idle_timeout_s = float(idle_timeout_s) if idle_timeout_s is not None else None
        self._cpu_threads = cpu_threads
        self._clock = clock
        self._lock = threading.RLock()
        self._in_flight = 0
        self._last_used: float | None = None
        self._threads_configured = False
        # Descriptive pseudo-URL so status/diagnostics can tell at a glance that
        # this model embeds in-process rather than via an engine subprocess.
        self._base_url = f"in-process://{device}/{profile.model_id}"
        self._pipeline = EmbeddingPipeline(
            config,
            model_name=profile.model_name,
            device=device,
            batch_size=profile.batch_size,
            max_seq_length=profile.max_seq_length,
        )

    def _configure_cpu_threads_locked(self) -> None:
        if self._threads_configured or self._cpu_threads is None or self._device != "cpu":
            return
        self._threads_configured = True
        try:
            import torch  # type: ignore[import-not-found]

            torch.set_num_threads(self._cpu_threads)
        except Exception:
            logger.debug(
                "Could not apply cpu_threads=%d to torch", self._cpu_threads, exc_info=True
            )

    def _ensure_loaded_locked(self) -> None:
        self._configure_cpu_threads_locked()
        if not self._pipeline.is_loaded:
            self._pipeline.warm_up()
        self._last_used = self._clock()

    # -- embedding interface -------------------------------------------------

    def embed_query(self, text: str) -> np.ndarray[Any, Any]:
        """Embed a single query string (with the model's query prefix)."""
        prefixed = f"{self._query_prefix}{text}" if self._query_prefix else text
        with self._lock:
            self._ensure_loaded_locked()
            self._in_flight += 1
        try:
            return self._pipeline.embed_query(prefixed)
        finally:
            with self._lock:
                self._in_flight -= 1
                self._last_used = self._clock()

    def embed_texts(self, texts: list[str]) -> np.ndarray[Any, Any]:
        """Embed a batch of texts (no query prefix; matches indexing semantics)."""
        if not texts:
            raise ValueError("Cannot embed an empty list of texts")
        with self._lock:
            self._ensure_loaded_locked()
            self._in_flight += 1
        try:
            return self._pipeline.embed_texts(texts)
        finally:
            with self._lock:
                self._in_flight -= 1
                self._last_used = self._clock()

    @property
    def dimension(self) -> int:
        """Embedding dimensionality."""
        return self._dim

    @dimension.setter
    def dimension(self, value: int) -> None:
        self._dim = value

    @property
    def idle_timeout_s(self) -> float | None:
        """Configured idle-unload timeout in seconds, or None/0 when disabled."""
        return self._idle_timeout_s

    @property
    def last_used_at(self) -> float | None:
        """Monotonic timestamp of the most recent load or embed completion."""
        with self._lock:
            return self._last_used

    # -- lifecycle -----------------------------------------------------------

    def warm_up(self) -> None:
        """Pre-load the CPU model so the first query is fast."""
        with self._lock:
            self._ensure_loaded_locked()

    def is_ready(self) -> bool:
        """True when the CPU model is currently resident in memory."""
        with self._lock:
            return self._pipeline.is_loaded

    def spinup(self) -> dict[str, object]:
        """Load the model into (CPU) memory."""
        self.warm_up()
        return {"status": "ready", "model_loaded": True}

    def spindown(self) -> dict[str, object]:
        """Release the model weights and reclaim CPU memory."""
        with self._lock:
            if self._in_flight > 0:
                return {"status": "busy", "model_loaded": self._pipeline.is_loaded}
            self._pipeline.unload()
            self._last_used = None
        gc.collect()
        return {"status": "unloaded", "model_loaded": False}

    def unload_if_idle(self, now: float | None = None) -> bool:
        """Unload model weights if loaded, idle past ``idle_timeout_s``, and not in use."""
        if self._idle_timeout_s is None or self._idle_timeout_s <= 0.0:
            return False
        unloaded = False
        idle_elapsed = 0.0
        with self._lock:
            if not self._pipeline.is_loaded or self._in_flight > 0 or self._last_used is None:
                return False
            current = self._clock() if now is None else now
            idle_elapsed = current - self._last_used
            if idle_elapsed < self._idle_timeout_s:
                return False
            self._pipeline.unload()
            self._last_used = None
            unloaded = True
        if unloaded:
            gc.collect()
            logger.info(
                "In-process query embedder '%s' unloaded after %.1fs idle",
                self.model_id,
                idle_elapsed,
            )
        return unloaded

    def health(self) -> dict[str, object]:
        """Health snapshot shaped like ``EngineClient.health()``."""
        with self._lock:
            loaded = self._pipeline.is_loaded
        return {
            "status": "ok",
            "gpu_deps_installed": True,
            "model_loaded": loaded,
            "model_name": self._pipeline._model_name,
            "device": self._device,
            "cuda_available": False,
            "detail": None,
        }

    def close(self) -> None:
        """Release the model on shutdown."""
        with self._lock:
            self._pipeline.unload()
            self._last_used = None
        gc.collect()
