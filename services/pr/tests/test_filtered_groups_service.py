"""Isolated services/pr tests for gen-4 filtered client and local host config."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests_service.__main__ import main
from agent_pull_requests_service.filtered_client import PopulationClient
from agent_pull_requests_service.local_client import LocalClientError


def test_population_client_gen4_storage_binding_and_cli_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(LocalClientError, match="unsupported filtered storage version"):
        PopulationClient(tmp_path / "sock", "ns-1", "proj", storage_version=5)

    client4 = PopulationClient(tmp_path / "sock", "ns-1", "proj", storage_version=4)
    assert client4.storage == "repository_cache_version:4"
    cap_doc: dict[str, Any] = {
        "protocol": "agent-pull-requests.filtered-population/v1",
        "namespace": "ns-1",
        "repository_key": "a" * 64,
        "continuing": True,
        "storage": "repository_cache_version:4",
        "forge_writes": False,
        "task_emissions": False,
        "assigned_groups": "native-container-ids/v1",
    }
    client4._accept_selection(cap_doc)
    assert client4.binding == {
        "protocol": "agent-pull-requests.filtered-population/v1",
        "namespace": "ns-1",
        "repository_key": "a" * 64,
        "storage": "repository_cache_version:4",
    }

    # Gen-3 client rejects gen-4 capabilities and preserves legacy 3-key binding on gen-3.
    client3 = PopulationClient(tmp_path / "sock", "ns-1", "proj")
    with pytest.raises(LocalClientError):
        client3._accept_selection(cap_doc)
    client3._accept_selection({**cap_doc, "storage": "repository_cache_version:3"})
    assert client3.binding is not None and "storage" not in client3.binding

    # CLI propagates --storage-version 4 into PopulationClient.
    seen_storage: list[str] = []

    def fake_request(self: PopulationClient, _op: str, _payload: dict[str, Any]) -> dict[str, Any]:
        seen_storage.append(self.storage)
        return {"subscription": {"registration_id": "reg-1"}}

    monkeypatch.setattr(PopulationClient, "request", fake_request)
    rc = main([
        "population-subscribe", "--socket", str(tmp_path / "sock"),
        "--namespace", "ns-1", "--target", "proj", "--storage-version", "4",
        "--request-id", "req-1", "--definition", "team",
    ])
    assert rc == 0
    assert seen_storage == ["repository_cache_version:4"]
