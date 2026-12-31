"""Local compatibility adapter. Queue, query, workers and zdd remain core-owned."""

from __future__ import annotations

import importlib
import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from types import ModuleType
from typing import TYPE_CHECKING

from .config import HostConfig

if TYPE_CHECKING:
    from agent_procutil.owned_process import OwnedCleanupError

PROVIDER_SOURCE_CONTRACT = "external-provider-source-v1"
_runtime_lookup_cleanup: OwnedCleanupError | None = None
_runtime_admission_lock = threading.RLock()


class NativeRuntimeUnavailable(RuntimeError):
    """The optional hosted runtime or required core contract is unavailable."""


@contextmanager
def _runtime_admission() -> Iterator[None]:
    if not _runtime_admission_lock.acquire(blocking=False):
        raise NativeRuntimeUnavailable("worker runtime admission already in progress")
    try:
        yield
    finally:
        _runtime_admission_lock.release()


def _settle_runtime_lookup_locked() -> None:
    global _runtime_lookup_cleanup
    if _runtime_lookup_cleanup is None:
        return
    import time

    pending = _runtime_lookup_cleanup
    try:
        pending.retry_cleanup(deadline=time.monotonic() + 5.0)
    except Exception as exc:
        raise pending from exc
    _runtime_lookup_cleanup = None


def _settle_runtime_lookup() -> None:
    with _runtime_admission():
        _settle_runtime_lookup_locked()


def _worker_python(python: str) -> str:
    import subprocess

    from agent_procutil.managed_python import resolve_runtime_python
    from agent_procutil.owned_process import OwnedCleanupError, OutputLimitExceeded

    global _runtime_lookup_cleanup
    with _runtime_admission():
        _settle_runtime_lookup_locked()
        try:
            return resolve_runtime_python(python, uv=os.environ.get("AGENT_INDEX_UV"))
        except OwnedCleanupError as exc:
            _runtime_lookup_cleanup = exc
            _settle_runtime_lookup_locked()
            raise NativeRuntimeUnavailable(
                "worker runtime lookup failed; retained native cleanup completed"
            ) from exc
        except (subprocess.TimeoutExpired, OutputLimitExceeded) as exc:
            raise NativeRuntimeUnavailable(f"worker runtime lookup failed: {exc}") from exc


@contextmanager
def core_environment(config: HostConfig) -> Iterator[None]:
    with _runtime_admission():
        selected = config.core_environment()
        owned = {
            key: value for key, value in os.environ.items()
            if key.startswith("AGENT_INDEX_") or key == "COPILOT_EXTENSIONS_CONTEXT"
        }
        # Isolate from ambient plugin/cell/engine selections; children inherit
        # this snapshot, including legacy core workers and zdd successors.
        try:
            for key in owned:
                del os.environ[key]
            os.environ.update(selected)
            yield
        finally:
            for key in list(os.environ):
                if key.startswith("AGENT_INDEX_") or key == "COPILOT_EXTENSIONS_CONTEXT":
                    del os.environ[key]
            os.environ.update(owned)


def require_model_policy(config: HostConfig) -> None:
    """Refuse a configured model policy an older core would silently drop."""
    if config.prose is None and not config.cpu_queries:
        return
    from agent_index.index_config import IndexConfig

    effective = IndexConfig()
    if config.prose is not None:
        prose = effective.model_profiles.get("prose")
        requested = config.prose
        if prose is None or (
            prose.model_name, prose.engine_port, prose.query_prefix, prose.max_seq_length,
        ) != (requested.model, requested.port, requested.query_prefix, requested.max_seq_length):
            raise NativeRuntimeUnavailable("selected core does not support the configured prose profile")
    if config.cpu_queries:
        if not effective.search_in_process or effective.query_device != "cpu":
            raise NativeRuntimeUnavailable("selected core does not support in-process CPU queries")
        try:
            for name in ("torch", "sentence_transformers"):
                importlib.import_module(name)
            embedder = importlib.import_module("agent_index_engine.query_embedder")
            if not callable(getattr(embedder, "InProcessQueryEmbedder", None)):
                raise ImportError("CPU query embedder is not callable")
        except (ImportError, OSError, RuntimeError) as exc:
            raise NativeRuntimeUnavailable(
                "in-process CPU queries require importable torch, sentence-transformers "
                "and agent-index-engine in the service runtime"
            ) from exc


def require_isolated_cpu_queries() -> None:
    """Verify the same isolated interpreter the native deploy launches."""
    import subprocess

    from agent_index.config import host_runtime_python
    from agent_procutil import no_window_kwargs

    python = str(host_runtime_python())
    source = (
        "import torch, sentence_transformers\n"
        "from agent_index_engine.query_embedder import InProcessQueryEmbedder\n"
        "assert callable(InProcessQueryEmbedder)\n"
    )
    try:
        probe = subprocess.run(
            [python, "-I", "-c", source], capture_output=True, timeout=15,
            check=False, **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NativeRuntimeUnavailable("isolated CPU query runtime probe could not finish") from exc
    if probe.returncode:
        raise NativeRuntimeUnavailable(
            "in-process CPU query packages must be installed in the isolated successor runtime; "
            "PYTHONPATH-only dependencies are not supported"
        )


def _require_provider_support() -> None:
    try:
        contract = importlib.import_module("agent_index.indexing.provider_sources")
        require = getattr(contract, "require_execution", None)
        if (
            getattr(contract, "CONTRACT_ID", None) != PROVIDER_SOURCE_CONTRACT
            or not callable(require)
        ):
            raise RuntimeError("invalid provider-source contract declaration")
        engine = importlib.import_module("agent_index.indexing.engine")
        worker = importlib.import_module("agent_index.indexing.worker")
        require(getattr(engine, "run_reindex", None), getattr(worker, "run_worker", None))
    except (ImportError, RuntimeError) as exc:
        raise NativeRuntimeUnavailable(
            f"selected core/default worker cannot satisfy {PROVIDER_SOURCE_CONTRACT}: {exc}; "
            "provision a compatible installed library before using provider sources"
        ) from exc


def load_core(*, native: bool = False, provider_sources: bool = False) -> ModuleType:
    with _runtime_admission():
        return _load_core(native=native, provider_sources=provider_sources)


def _load_core(*, native: bool, provider_sources: bool) -> ModuleType:
    if native:
        _settle_runtime_lookup()
    try:
        config = importlib.import_module("agent_index.config")
        if getattr(config, "SOURCE_MODE_ENV", None) != "AGENT_INDEX_SOURCE_MODE":
            raise NativeRuntimeUnavailable(
                "agent-index core lacks the explicit-source compatibility seam; "
                "provision a compatible library before serving or deploying"
            )
        if provider_sources:
            _require_provider_support()
        if native:
            for name in (
                "fastapi", "uvicorn", "pydantic", "numpy", "pyarrow", "lancedb",
                "tree_sitter", "agent_index.indexing.task_store", "agent_index.indexing.runner",
            ):
                importlib.import_module(name)
        return importlib.import_module("agent_index.__main__")
    except ImportError as exc:
        extra = "[native]" if native else ""
        raise NativeRuntimeUnavailable(
            f"runtime dependency unavailable ({exc.name}): "
            f"provision agent-index-service{extra} with a compatible agent-index library"
        ) from exc


def require_installed_core(*, provider_sources: bool = False) -> None:
    """Core deploy/worker children use -I, not a checkout's PYTHONPATH."""
    with _runtime_admission():
        _require_installed_core(provider_sources=provider_sources)


def _require_installed_core(*, provider_sources: bool) -> None:
    _settle_runtime_lookup_locked()
    import json
    import subprocess
    from pathlib import Path

    import agent_index
    from agent_procutil import no_window_kwargs

    python = sys.executable
    source = (
        "import json,agent_index\n"
        "from agent_index.config import SOURCE_MODE_ENV\n"
        "identity=[agent_index.__file__, SOURCE_MODE_ENV]\n"
    )
    if provider_sources:
        load_core(provider_sources=True)
        python = _worker_python(python)
        source += (
            "from agent_index.indexing import engine,worker\n"
            "from agent_index.indexing.provider_sources import CONTRACT_ID,require_execution\n"
            f"if CONTRACT_ID != {PROVIDER_SOURCE_CONTRACT!r}:\n"
            "    raise RuntimeError('unsupported provider-source contract')\n"
            "require_execution(engine.run_reindex,worker.run_worker)\n"
            "identity.append(CONTRACT_ID)\n"
        )
    source += "print(json.dumps(identity))\n"
    try:
        probe = subprocess.run(
            [python, "-I", "-c", source],
            capture_output=True, text=True, timeout=15, check=False, **no_window_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        raise NativeRuntimeUnavailable("isolated core import probe timed out after 15s") from exc
    try:
        identity = json.loads(probe.stdout) if probe.returncode == 0 else None
    except ValueError:
        identity = None
    if (
        not isinstance(identity, list) or len(identity) != (3 if provider_sources else 2)
        or not isinstance(identity[0], str)
        or not isinstance(agent_index.__file__, str)
        or identity[1] != "AGENT_INDEX_SOURCE_MODE"
        or Path(identity[0]).resolve() != Path(agent_index.__file__).resolve()
        or (provider_sources and identity[2] != PROVIDER_SOURCE_CONTRACT)
    ):
        contract = f" with {PROVIDER_SOURCE_CONTRACT}" if provider_sources else ""
        raise NativeRuntimeUnavailable(
            f"execution needs this compatible agent-index library{contract} installed in "
            "the selected worker interpreter; PYTHONPATH-only, mismatched or unsupported "
            "core imports cannot start isolated workers or zdd successors"
        )
