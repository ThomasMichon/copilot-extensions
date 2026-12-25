"""Fresh CLI workers discover providers without inheriting a server registry."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs
from test_provider_delta import Receiver

from agent_index.index_config import IndexConfig
from agent_index.indexing import worker
from agent_index.indexing.state import IndexState
from agent_index.indexing.task_store import TaskStatus, TaskStore
from agent_index.store.source_layout import LAYOUT, initialize_source_store

pytestmark = [pytest.mark.portfolio_tier("T3"), pytest.mark.effect("filesystem")]

SOURCE = "fixture:repo"
CONTENT = 'def provided():\n    return "external fixture"\n'
DRIVER = r"""
import hashlib
import json
import socket
import sys
from pathlib import Path

import numpy as np

from agent_index.__main__ import main
from agent_index.indexing import embedding_runtime
from agent_index.indexing import worker
from agent_index.indexing import engine
from agent_index.indexing.embedding_runtime import EmbeddingRuntime
from agent_index.indexing.provider_sources import require_execution
from agent_index.sources import registered_source_prefixes

assert "fixture" not in registered_source_prefixes()
assert hashlib.sha256(Path(worker.__file__).read_bytes()).hexdigest() == sys.argv[2]
require_execution(engine.run_reindex, worker.run_worker)

def refuse_network(*args, **kwargs):
    raise AssertionError("real network is forbidden in the worker fixture")

socket.create_connection = refuse_network
socket.socket.connect = refuse_network

class Client:
    def __init__(self, profile):
        self.profile = profile
        self.model_id = profile.model_id

    def embed_texts(self, texts):
        print(json.dumps({"embedded": texts}), flush=True)
        return np.ones((len(texts), self.profile.dim), dtype=np.float32)

    def close(self):
        pass

embedding_runtime.default_embedding_runtime = lambda: EmbeddingRuntime(
    Client, refuse_network, refuse_network, manage_engines=False,
)
raise SystemExit(main(["index-worker", "--task", sys.argv[1]]))
"""


def _fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_type: str = "fixture",
    *, source: str = SOURCE,
) -> tuple[Receiver, TaskStore]:
    inline = {"corpus": {"sources": [{"name": source, "type": source_type}]}}
    for key, value in {
        "AGENT_INDEX_HOME": str(tmp_path / "home"),
        "AGENT_INDEX_DATA_DIR": str(tmp_path / "data"),
        "AGENT_INDEX_PROVIDERS_DIR": str(tmp_path / "providers.d"),
        "AGENT_INDEX_SOURCE_MODE": "explicit",
        "AGENT_INDEX_CONFIG_DATA_B64": base64.urlsafe_b64encode(
            json.dumps(inline).encode()
        ).decode(),
        "AGENT_INDEX_MACHINE": "fixture-host",
        "AGENT_INDEX_INDEXER_NICE": "0",
        "AGENT_INDEX_CLUSTER_ENABLED": "0",
        "AGENT_INDEX_STORE_LAYOUT": LAYOUT,
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AGENT_INDEX_SOURCES", raising=False)
    receiver = Receiver(tmp_path, new=False)
    receiver.config["snapshot_entries"] = [
        {
            "source": source,
            "path": "provided.py",
            "content": CONTENT,
            "language": "python",
        }
    ]
    receiver.save()
    directory = tmp_path / "providers.d"
    directory.mkdir()
    (directory / "fixture.json").write_text(
        json.dumps(
            {
                "source_name": "fixture",
                "command": [sys.executable, str(receiver.script)],
            }
        ),
        encoding="utf-8",
    )
    return receiver, TaskStore(tmp_path / "data" / "tasks.db")


def _run(
    store: TaskStore, tmp_path: Path, *, source: str = SOURCE,
) -> tuple[subprocess.CompletedProcess[str], str]:
    task = store.enqueue(source=source)
    claimed = store.dequeue_next()
    assert claimed is not None and claimed.id == task.id
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            DRIVER,
            task.id,
            hashlib.sha256(Path(worker.__file__).read_bytes()).hexdigest(),
        ],
        cwd=tmp_path,
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=40,
        **no_window_kwargs(),
    )
    return result, task.id


@pytest.mark.parametrize("source_type", ["fixture", "provider"])
def test_fresh_cli_default_worker_discovers_provider_and_reuses_unchanged_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_type: str,
) -> None:
    receiver, tasks = _fixture(tmp_path, monkeypatch, source_type)
    (tmp_path / "providers.d" / "collision.json").write_text(
        json.dumps(
            {
                "source_name": "git",
                "command": [sys.executable, str(receiver.script)],
            }
        ),
        encoding="utf-8",
    )
    first, task_id = _run(tasks, tmp_path)
    assert first.returncode == 0, first.stderr
    task = tasks.get_task(task_id)
    assert task is not None
    assert task.status == TaskStatus.COMPLETE, (task.error, task.result_stats, first.stderr)
    assert "prefix-collision" in first.stderr
    assert any('"embedded":' in line for line in first.stdout.splitlines())
    config = IndexConfig()
    store = initialize_source_store(config)
    document = store.get_document(SOURCE, "provided.py")
    assert document is not None and document.content == CONTENT.rstrip()
    assert IndexState.load(config.state_file).sources[SOURCE].last_commit == "metadata-tip"
    before = store.projection_snapshot()
    calls = len(receiver.calls())

    second, task_id = _run(tasks, tmp_path)
    assert second.returncode == 0, second.stderr
    task = tasks.get_task(task_id)
    assert task is not None
    assert task.status == TaskStatus.COMPLETE, (task.error, task.result_stats, second.stderr)
    assert '"embedded":' not in second.stdout
    assert store.projection_snapshot() == before
    assert receiver.calls()[calls:] == [
        ["content-current-commit", "--source", SOURCE],
        ["content-list-paths", "--source", SOURCE],
        ["content-discover-changed", "--source", SOURCE, "--last-commit", "metadata-tip"],
    ]


@pytest.mark.parametrize("manifest", ["missing", "invalid"])
@pytest.mark.parametrize("source_type", ["fixture", "provider"])
def test_unavailable_external_manifest_is_not_empty_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest: str,
    source_type: str,
) -> None:
    receiver, tasks = _fixture(tmp_path, monkeypatch, source_type)
    seeded, task_id = _run(tasks, tmp_path)
    assert seeded.returncode == 0, seeded.stderr
    seeded_task = tasks.get_task(task_id)
    assert seeded_task is not None and seeded_task.status == TaskStatus.COMPLETE
    config = IndexConfig()
    store = initialize_source_store(config)
    before = store.projection_snapshot(), config.state_file.read_bytes()
    calls = len(receiver.calls())
    path = tmp_path / "providers.d" / "fixture.json"
    path.write_text(
        json.dumps({"source_name": "fixture", "command": [str(tmp_path / "absent")]})
        if manifest == "missing"
        else "{invalid",
        encoding="utf-8",
    )
    result, task_id = _run(tasks, tmp_path)
    task = tasks.get_task(task_id)
    assert task is not None
    if source_type == "provider":
        assert result.returncode == 1, result.stderr
        assert task.status == TaskStatus.FAILED
        assert task.error is not None and "External provider required" in task.error
    else:
        assert result.returncode == 0, result.stderr
        assert task.status == TaskStatus.PARTIAL
        assert task.result_stats is not None
        assert task.result_stats["sources_failed"][0]["source"] == SOURCE
        assert "Unknown source" in task.result_stats["sources_failed"][0]["error"]
    assert len(receiver.calls()) == calls
    assert '"embedded":' not in result.stdout
    assert (store.projection_snapshot(), config.state_file.read_bytes()) == before


def test_selected_collision_refuses_before_builtin_or_store_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = "git:external-only"
    receiver, tasks = _fixture(tmp_path, monkeypatch, "provider", source=source)
    (tmp_path / "providers.d" / "fixture.json").write_text(
        json.dumps({
            "source_name": "git", "command": [sys.executable, str(receiver.script)],
        }),
        encoding="utf-8",
    )
    config = IndexConfig()
    assert not config.lance_dir.exists() and not config.state_file.exists()
    result, task_id = _run(tasks, tmp_path, source=source)
    assert result.returncode == 1, result.stderr
    task = tasks.get_task(task_id)
    assert task is not None and task.status == TaskStatus.FAILED
    assert task.error is not None and "External provider required" in task.error
    assert "prefix-collision" in result.stderr
    assert receiver.calls() == []
    assert '"embedded":' not in result.stdout
    assert not config.lance_dir.exists() and not config.state_file.exists()


def test_typed_hint_selection_requires_the_same_manifest_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_provider_hints import claim, hint_receiver

    from agent_index import sources
    from agent_index.indexing.engine import SourceSpec, _connector_kwargs
    from agent_index.indexing.hinted_crawl import prepare_hint_connector
    from agent_index.sources.base import SourceConnector
    from agent_index.sources.providers import discover_and_register_providers

    receiver = hint_receiver(tmp_path)
    receiver.save()
    directory = tmp_path / "providers.d"
    directory.mkdir()
    (directory / "forge.json").write_text(
        json.dumps({
            "source_name": "forge", "command": [sys.executable, str(receiver.script)],
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(sources, "_CONNECTORS", dict(sources._CONNECTORS))
    discover_and_register_providers(directory)
    configured = [SourceSpec(name="forge", type="provider")]
    selected = prepare_hint_connector("forge", False, claim(), configured, _connector_kwargs)
    assert selected.source_name == claim().canonical_family
    calls = receiver.calls()
    assert calls == [["content-current-commit", "--source", "forge"]]

    def refuse_builtin(**_kwargs: object) -> SourceConnector:
        pytest.fail("hint selection constructed a non-provider connector")

    monkeypatch.setitem(sources._CONNECTORS, "forge", refuse_builtin)
    with pytest.raises(ValueError, match="External provider required"):
        prepare_hint_connector("forge", False, claim(), configured, _connector_kwargs)
    assert receiver.calls() == calls


def test_project_provider_does_not_inherit_checkout_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_index import config as runtime
    from agent_index.indexing.engine import SourceSpec, configured_source_specs, source_scope_hash

    receiver, tasks = _fixture(tmp_path, monkeypatch, "provider")
    project = tmp_path / "project"
    declaration = project / ".agent-index" / "config.yaml"
    declaration.parent.mkdir(parents=True)
    declaration.write_text(
        json.dumps({"corpus": {"sources": [
            {"name": SOURCE, "type": "provider"}, {"name": "git:local", "type": "git"},
        ]}}),
        encoding="utf-8",
    )
    monkeypatch.delenv("AGENT_INDEX_SOURCE_MODE")
    monkeypatch.delenv("AGENT_INDEX_CONFIG_DATA_B64")
    monkeypatch.setenv("AGENT_INDEX_REPO", str(project))
    monkeypatch.setenv("AGENT_INDEX_EFFECTIVE_CONFIG", str(declaration))
    monkeypatch.setenv("AGENT_INDEX_CONFIG", str(tmp_path / "absent-machine.yaml"))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(tmp_path / "worktrees"))
    contributed = runtime.read_corpus_sources()
    assert contributed[0]["_repo_path"] == str(project)
    projected = {spec.name: spec for spec in configured_source_specs()}
    assert projected[SOURCE].repo_path is None
    assert source_scope_hash(projected["git:local"]) == source_scope_hash(
        SourceSpec(name="git:local", type="git", repo_path=str(project)),
    )

    result, task_id = _run(tasks, tmp_path)
    assert result.returncode == 0, result.stderr
    task = tasks.get_task(task_id)
    assert task is not None and task.status == TaskStatus.COMPLETE
    config = IndexConfig()
    document = initialize_source_store(config).get_document(SOURCE, "provided.py")
    assert document is not None and document.content == CONTENT.rstrip()
    assert IndexState.load(config.state_file).sources[SOURCE].last_commit == "metadata-tip"
    assert receiver.calls()
