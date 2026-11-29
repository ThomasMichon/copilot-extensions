"""Fresh engine processes retain external hint intent and defer all effects."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from agent_procutil import no_window_kwargs
from test_provider_acquisition_integration import DRIVER
from test_provider_delta import ENTRY, FAMILY
from test_provider_hints import claim, hint_receiver

from agent_index.index_config import IndexConfig, ModelProfile
from agent_index.indexing.path_index import PathIndex
from agent_index.indexing.pending_crawl import PendingCrawls
from agent_index.indexing.state import IndexState
from agent_index.store.source_layout import LAYOUT, initialize_source_store
from agent_index.store.multi_model_store import MultiModelStore

pytestmark = [pytest.mark.portfolio_tier("T3"), pytest.mark.effect("filesystem")]


def test_external_hints_resume_native_engine_without_reacquiring_acknowledged_unit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_INDEX_STORE_LAYOUT", LAYOUT)
    receiver = hint_receiver(tmp_path, base="base")
    receiver.config["metadata"]["source_delta"]["change_hints_versions"] = []
    receiver.config["delta"] = {
        "version": 1, "commit": "base", "complete": True, "deletions": [],
        "upserts": [{**ENTRY, "path": name} for name in ("keep.md", "gone.md")],
    }
    profile = ModelProfile("a", "fixture", dim=2, table_name="vectors_a")
    config = IndexConfig(
        data_dir=tmp_path / "data", model_profiles={"a": profile}, cluster_enabled=False,
    )
    config.ensure_dirs()
    (tmp_path / "claim.json").write_text(claim().to_json(), encoding="utf-8")

    def run(*, hinted: bool = False) -> subprocess.CompletedProcess[str]:
        receiver.save()
        return subprocess.run(
            [sys.executable, "-c", DRIVER, str(tmp_path), "1", "forge",
             *(["hinted"] if hinted else [])],
            capture_output=True, text=True, timeout=30, **no_window_kwargs(),
        )

    def open_store() -> MultiModelStore:
        store = initialize_source_store(config)
        store.register_model(profile)
        return store

    seeded = run()
    assert seeded.returncode == 0, seeded.stderr
    before = open_store().projection_snapshot()
    receiver.config["metadata"]["source_delta"]["change_hints_versions"] = [1]
    receiver.config["fail_acquisition"] = True
    interrupted = run(hinted=True)
    assert interrupted.returncode == 1, interrupted.stderr
    assert "temporarily unavailable" in interrupted.stderr
    assert not any(line.startswith("{") for line in interrupted.stdout.splitlines())
    assert open_store().projection_snapshot() == before
    assert PathIndex(tmp_path / "paths.db").count() == 2
    assert IndexState.load(config.state_file).sources["forge"].last_commit == "base"
    assert PendingCrawls(PathIndex(tmp_path / "paths.db")).sources() == ["forge"]
    receiver.config["fail_acquisition"] = False
    receiver.config["metadata"]["commit"] = "later-informational-tip"
    resumed = run(hinted=True)
    assert resumed.returncode == 0, resumed.stderr
    assert any(line.startswith("{") for line in resumed.stdout.splitlines())
    store = open_store()
    assert store.get_document(FAMILY, "keep.md") is not None
    assert store.get_document(FAMILY, "gone.md") is None
    new = store.get_document(FAMILY, "new.md")
    second = store.get_document(FAMILY, "second.md")
    assert new is not None and new.content == ENTRY["content"]
    assert second is not None and second.content == ENTRY["content"]
    assert IndexState.load(config.state_file).sources["forge"].last_commit == "base"
    assert PendingCrawls(PathIndex(tmp_path / "paths.db")).sources() == []
    requests = [json.loads(line) for line in (tmp_path / "hint-requests.jsonl").read_text().splitlines()]
    assert requests == [claim().to_dict()] * 3
    calls = [call for call in receiver.calls() if "--change-hints-version" in call]
    assert sum("--cursor=-next" not in call for call in calls) == 1
