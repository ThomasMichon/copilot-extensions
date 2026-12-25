"""Provider bootstrap belongs only to admitted default-worker execution."""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "plugins/agent-index/src/agent_index"


class Status(str, Enum):
    PROCESSING = "processing"
    COMPLETE = "complete"
    PARTIAL = "partial"
    CANCELLED = "cancelled"
    FAILED = "failed"


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    modules: dict[str, Any] = {}
    for package in (
        "agent_index",
        "agent_index.indexing",
        "agent_index.sources",
        "agent_procutil",
    ):
        module = ModuleType(package)
        module.__path__ = []
        monkeypatch.setitem(sys.modules, package, module)
        modules[package] = module
    for name in (
        "config",
        "index_config",
        "indexing.engine",
        "indexing.runner",
        "indexing.change_hints_contract",
        "indexing.source_ownership",
        "indexing.task_store",
        "runtime_version",
        "indexing.priority",
        "sources.providers",
    ):
        module = ModuleType("agent_index." + name)
        monkeypatch.setitem(sys.modules, module.__name__, module)
        parent, _, attribute = module.__name__.rpartition(".")
        monkeypatch.setattr(modules[parent], attribute, module, raising=False)
        modules[module.__name__] = module
    cleanup = ModuleType("agent_procutil.owned_process")
    setattr(cleanup, "OwnedCleanupError", type("OwnedCleanupError", (Exception,), {}))
    monkeypatch.setitem(sys.modules, cleanup.__name__, cleanup)
    modules["agent_index.index_config"].IndexConfig = SimpleNamespace
    modules["agent_index.indexing.runner"].IndexingCancelled = type(
        "IndexingCancelled",
        (Exception,),
        {},
    )
    contract = modules["agent_index.indexing.change_hints_contract"]
    contract.WORKER_HINT_REFUSAL = "fixture refusal"
    contract.execution_versions = lambda call: getattr(
        call, "change_hints_versions", ()
    )
    modules["agent_index.indexing.task_store"].TaskStatus = Status
    spec = importlib.util.spec_from_file_location(
        "agent_index.indexing.worker",
        SOURCE / "indexing/worker.py",
    )
    assert spec is not None and spec.loader is not None
    worker = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, worker)
    spec.loader.exec_module(worker)
    return SimpleNamespace(worker=worker, modules=modules)


def _setup(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any, Any, list[str]]:
    worker = api.worker
    modules = api.modules
    events: list[str] = []
    task = SimpleNamespace(
        source="fixture:repo",
        full=False,
        status=Status.PROCESSING,
        change_hints=None,
        attempt_count=1,
    )
    store = SimpleNamespace(
        get_task=lambda _: task,
        set_worker=lambda *args: events.append("identity"),
        set_result_stats=lambda *args: events.append("result"),
        update_progress=lambda *args: None,
        update_status=lambda _, status, *args: setattr(task, "status", status),
    )
    config = SimpleNamespace(data_dir=Path("fixture-data"), indexer_nice=0)
    monkeypatch.setattr(
        modules["agent_index.indexing.task_store"],
        "TaskStore",
        lambda _: store,
        raising=False,
    )
    monkeypatch.setattr(worker, "_install_signal_handlers", lambda _: None)
    for name, attribute, callback in (
        ("indexing.priority", "lower_current_process_priority", lambda _: None),
        ("config", "machine_id", lambda: "fixture"),
        ("runtime_version", "current_runtime_version", lambda: "fixture"),
    ):
        monkeypatch.setattr(
            modules["agent_index." + name], attribute, callback, raising=False
        )

    @contextmanager
    def writer(*args: Any, **kwargs: Any) -> Iterator[None]:
        events.append("locked")
        try:
            yield
        finally:
            events.append("unlocked")

    monkeypatch.setattr(
        modules["agent_index.indexing.source_ownership"],
        "source_writer",
        writer,
        raising=False,
    )
    monkeypatch.setattr(
        modules["agent_index.sources.providers"],
        "discover_and_register_providers",
        lambda: events.append("discover"),
        raising=False,
    )
    return worker, task, config, events


def test_default_bootstrap_runs_once_under_writer_before_indexing(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, task, config, events = _setup(api, monkeypatch)

    def index(**kwargs: Any) -> dict[str, object]:
        assert kwargs["config"] is config
        assert kwargs["source"] == task.source
        events.append("index")
        return {}

    monkeypatch.setattr(
        api.modules["agent_index.indexing.engine"], "run_reindex", index, raising=False
    )
    assert worker.run_worker("task", config=config) == 0
    assert events == ["identity", "locked", "discover", "index", "unlocked", "result"]
    assert task.status == Status.COMPLETE


def test_explicit_consumer_indexer_does_not_discover_providers(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, task, config, events = _setup(api, monkeypatch)

    def index(**kwargs: Any) -> dict[str, object]:
        assert "config" not in kwargs
        events.append("custom")
        return {}

    assert worker.run_worker("task", config=config, indexer=index) == 0
    assert events == ["identity", "locked", "custom", "unlocked", "result"]
    assert task.status == Status.COMPLETE


@pytest.mark.parametrize(
    "status",
    [Status.COMPLETE, Status.PARTIAL, Status.CANCELLED],
    ids=["complete", "partial", "cancelled"],
)
def test_terminal_task_does_not_discover_providers(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    status: Status,
) -> None:
    worker, task, config, events = _setup(api, monkeypatch)
    task.status = status
    assert worker.run_worker("task", config=config) == 0
    assert task.status == status and not events


def test_point_executor_path_does_not_discover_providers(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, task, config, events = _setup(api, monkeypatch)
    executor = lambda _: None

    def point(selected: Any, store: Any, supplied: Any, callback: Any) -> int:
        assert selected is task and supplied is config and callback is executor
        events.append("point")
        return 2

    monkeypatch.setattr(worker, "_run_point_executor", point)
    assert worker.run_worker("task", config=config, point_executor=executor) == 2
    assert events == ["point"]


def test_discovery_exception_uses_normal_failed_task_settlement(
    api: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker, task, config, events = _setup(api, monkeypatch)

    def fail() -> None:
        events.append("discover")
        raise OSError("fixture registry unreadable")

    monkeypatch.setattr(
        api.modules["agent_index.sources.providers"],
        "discover_and_register_providers",
        fail,
    )
    monkeypatch.setattr(
        api.modules["agent_index.indexing.engine"],
        "run_reindex",
        lambda **_: pytest.fail("indexer entered"),
        raising=False,
    )
    assert worker.run_worker("task", config=config) == 1
    assert task.status == Status.FAILED
    assert events == ["identity", "locked", "discover", "unlocked"]
