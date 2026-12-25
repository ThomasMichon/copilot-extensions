"""Fresh native-engine resume counts only newly executed provider work."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from textwrap import indent
from typing import Any

import pytest
from agent_procutil import no_window_kwargs
from provider_work_fixture import http_audit, work_receiver
from test_provider_acquisition_integration import DRIVER
from test_provider_delta import ENTRY, FAMILY

from agent_index.index_config import IndexConfig, ModelProfile
from agent_index.indexing.path_index import PathIndex
from agent_index.indexing.pending_crawl import PendingCrawls
from agent_index.indexing.state import IndexState
from agent_index.store.source_layout import LAYOUT, initialize_source_store

pytestmark = [pytest.mark.portfolio_tier("T3"), pytest.mark.effect("filesystem")]

MEASURED_DRIVER = (
    "from agent_index.indexing.work_counts import measure_work\n"
    "with measure_work() as measured:\n"
    + indent(DRIVER, "    ")
    + "\nfrom dataclasses import asdict\nprint(json.dumps({'work_counts': asdict(measured)}))\n"
)


def test_native_resume_does_not_recount_retained_provider_units(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AGENT_INDEX_STORE_LAYOUT", LAYOUT)
    receiver = work_receiver(tmp_path, paged=True)
    receiver.config["metadata"]["source_delta"]["acquisition_page_versions"] = []
    receiver.config["delta"] = {
        "version": 1,
        "commit": "base",
        "complete": True,
        "deletions": [],
        "upserts": [{**ENTRY, "path": name} for name in ("keep.md", "gone.md")],
    }
    profile = ModelProfile("a", "fixture", dim=2, table_name="vectors_a")
    config = IndexConfig(
        data_dir=tmp_path / "data", model_profiles={"a": profile}, cluster_enabled=False
    )
    config.ensure_dirs()

    def run() -> subprocess.CompletedProcess[str]:
        receiver.save()
        return subprocess.run(  # noqa: S603 -- fixed driver and pytest-owned paths
            [sys.executable, "-c", MEASURED_DRIVER, str(tmp_path), "1"],
            capture_output=True,
            text=True,
            timeout=30,
            **no_window_kwargs(),
        )

    seeded = run()
    assert seeded.returncode == 0, seeded.stderr
    store = initialize_source_store(config)
    before = store.projection_snapshot()
    receiver.config["metadata"]["source_delta"]["acquisition_page_versions"] = [1]
    receiver.config["fail_acquisition"] = True
    interrupted = run()
    assert interrupted.returncode == 1 and "temporarily unavailable" in interrupted.stderr
    assert '"work_counts"' not in interrupted.stdout
    assert store.projection_snapshot() == before
    assert PendingCrawls(PathIndex(tmp_path / "paths.db")).sources() == ["alias"]
    assert IndexState.load(config.state_file).sources["alias"].last_commit == "base"
    receiver.config["fail_acquisition"] = False
    receiver.config["metadata"]["commit"] = "later-informational-tip"
    audit_start = len(http_audit(tmp_path))
    resumed = run()
    assert resumed.returncode == 0, resumed.stderr
    records: list[dict[str, Any]] = [
        json.loads(line) for line in resumed.stdout.splitlines() if line.startswith("{")
    ]
    counts = next(record["work_counts"] for record in records if "work_counts" in record)
    external = counts["external_by_source"]["forge"]
    audit = http_audit(tmp_path)[audit_start:]
    assert external["calls_attempted"] == external["calls_reported"] == len(audit) == 2
    assert external["calls_unavailable"] == 0
    assert external["http"]["attempts"] == 2
    assert external["http"]["response_bytes"] == sum(row["bytes"] for row in audit)
    assert external["acquisition_by_source"] == {
        FAMILY + ":commits": {
            "identity_records": 0,
            "item_body_records": 1,
            "comment_body_records": 0,
        },
    }
    assert counts["http"] is None and counts["acquisition_by_source"] == {}
    assert (
        sum(
            "--cursor=history" not in call
            for call in receiver.calls()
            if "--acquisition-page-version" in call
        )
        == 1
    )
    assert PendingCrawls(PathIndex(tmp_path / "paths.db")).sources() == []
    assert IndexState.load(config.state_file).sources["alias"].last_commit == "delta-tip"
    store = initialize_source_store(config)
    assert store.get_document(FAMILY, "keep.md") is not None
    assert store.get_document(FAMILY, "gone.md") is None
    assert store.get_document(FAMILY, "new.md") is not None
    assert store.get_document(FAMILY + ":commits", "history") is not None
