"""Isolated services/pr tests for gen-4 filtered client and local host config."""

from __future__ import annotations

from pathlib import Path
import json
import sys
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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux OS peer credential ingress")
def test_repository_filtered_v2_host_config_provisioning_and_mismatch_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_pull_requests_service.local_config import LocalHostConfig, core
    from test_filtered_foreground import selected_config  # type: ignore[import-not-found]

    _path, base_cfg, _state, _log = selected_config(tmp_path, sponsor=False)

    # 1. Invalid version/profile pairs fail before creating state root.
    for bad_ver, bad_prof in ((4, "repository-filtered/v1"), (3, "repository-filtered/v2")):
        bad_root = tmp_path / f"bad-{bad_ver}-{bad_prof.replace('/', '-')}"
        bad_cfg = {**base_cfg, "version": bad_ver, "profile": bad_prof, "root": str(bad_root)}
        with pytest.raises(ValueError, match="unsupported local host profile"):
            LocalHostConfig.parse(bad_cfg)
        assert not bad_root.exists()

    # 2. Gen-4 profile parses, provisions repository_cache_version: 4, and reopens cleanly.
    root_v4 = tmp_path / "gen4-root"
    cfg_v4 = LocalHostConfig.parse({
        **base_cfg, "version": 4, "profile": "repository-filtered/v2", "root": str(root_v4),
    })
    assert cfg_v4.filtered is True and cfg_v4.filtered_groups is True
    cfg_v4.provision()
    persisted = json.loads((root_v4 / "watch-replay.json").read_text(encoding="utf-8"))
    assert persisted["repository_cache_version"] == 4
    cfg_v4.store()._validate_owner(persisted)

    # 3. Gen-3 profile refuses to reopen gen-4 state, and still provisions gen-3 unchanged.
    cfg_v3_on_v4 = LocalHostConfig.parse({
        **base_cfg, "version": 3, "profile": "repository-filtered/v1", "root": str(root_v4),
    })
    assert cfg_v3_on_v4.filtered is True and cfg_v3_on_v4.filtered_groups is False
    with pytest.raises(ValueError):
        cfg_v3_on_v4.store()._validate_owner(persisted)

    root_v3 = tmp_path / "gen3-root"
    cfg_v3 = LocalHostConfig.parse({
        **base_cfg, "version": 3, "profile": "repository-filtered/v1", "root": str(root_v3),
    })
    cfg_v3.provision()
    assert json.loads((root_v3 / "watch-replay.json").read_text(encoding="utf-8"))["repository_cache_version"] == 3

    # 4. Older core lacking repository_filtered_groups is rejected before filesystem effects.
    from agent_pull_requests import watch_replay_store

    class _LegacyStore:
        def __init__(self, root: Path, namespace: str, *, repository_filtered: bool = False) -> None:
            pass

    monkeypatch.setattr(watch_replay_store, "ReplayStore", _LegacyStore)
    legacy_root = tmp_path / "legacy-core-root"
    with pytest.raises(ValueError, match="unsupported"):
        core(filtered=True, filtered_groups=True)
    assert not legacy_root.exists()
