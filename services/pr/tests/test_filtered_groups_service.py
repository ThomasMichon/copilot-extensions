"""Isolated services/pr tests for gen-4 filtered client and local host config."""

from __future__ import annotations

import json
import shutil
import sys
import uuid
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


@pytest.mark.skipif(sys.platform != "linux", reason="Linux OS peer credential ingress")
def test_repository_filtered_v2_host_config_provisioning_and_mismatch_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from test_filtered_foreground import selected_config  # type: ignore[import-not-found]

    from agent_pull_requests_service.local_config import LocalHostConfig, load_service_config

    _path, base_cfg, _state, _log = selected_config(tmp_path, sponsor=False)
    created_roots: list[Path] = []

    def _profile_cfg(tag: str, *, version: int, profile: str) -> tuple[Path, Path, dict[str, Any]]:
        root = tmp_path.parent / f"{tag}-{uuid.uuid4().hex[:6]}"
        created_roots.append(root)
        cfg: dict[str, Any] = {
            **base_cfg,
            "version": version,
            "profile": profile,
            "root": str(root),
            "repository_cache": {
                **base_cfg["repository_cache"],
                "socket": str(root / "local.sock"),
            },
        }
        cfg_path = tmp_path / f"{tag}.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        return root, cfg_path, cfg

    try:
        # 1. Invalid version/profile pairs fail before creating state root.
        for bad_ver, bad_prof in ((4, "repository-filtered/v1"), (3, "repository-filtered/v2")):
            bad_root, bad_path, _ = _profile_cfg(f"b{bad_ver}", version=bad_ver, profile=bad_prof)
            with pytest.raises(ValueError, match="unsupported local host profile"):
                load_service_config(bad_path)
            assert not bad_root.exists()

        # 2. Gen-4 profile parses, provisions repository_cache_version: 4, and reopens cleanly.
        _root_v4, path_v4, raw_v4 = _profile_cfg("g4", version=4, profile="repository-filtered/v2")
        cfg_v4 = load_service_config(path_v4)
        assert isinstance(cfg_v4, LocalHostConfig)
        assert cfg_v4.filtered is True and cfg_v4.filtered_groups is True
        cfg_v4.provision()
        persisted = json.loads(cfg_v4.store().path.read_text(encoding="utf-8"))
        assert persisted["repository_cache_version"] == 4
        cfg_v4.store()._validate_owner(persisted)

        # 3. Gen-3 profile refuses to reopen gen-4 state, and still provisions gen-3 unchanged.
        g3_on_g4_path = tmp_path / "g3-on-g4.json"
        g3_on_g4_path.write_text(
            json.dumps({**raw_v4, "version": 3, "profile": "repository-filtered/v1"}),
            encoding="utf-8",
        )
        cfg_v3_on_v4 = load_service_config(g3_on_g4_path)
        assert isinstance(cfg_v3_on_v4, LocalHostConfig)
        assert cfg_v3_on_v4.filtered is True and cfg_v3_on_v4.filtered_groups is False
        with pytest.raises(ValueError):
            cfg_v3_on_v4.store()._validate_owner(persisted)

        _root_v3, path_v3, _ = _profile_cfg("g3", version=3, profile="repository-filtered/v1")
        cfg_v3 = load_service_config(path_v3)
        assert isinstance(cfg_v3, LocalHostConfig)
        cfg_v3.provision()
        assert json.loads(cfg_v3.store().path.read_text(encoding="utf-8"))["repository_cache_version"] == 3

        # 4. Older core lacking repository_filtered_groups is rejected before filesystem effects.
        from agent_pull_requests import watch_replay_store

        class _LegacyStore:
            def __init__(self, root: Path, namespace: str, *, repository_filtered: bool = False) -> None:
                pass

        monkeypatch.setattr(watch_replay_store, "ReplayStore", _LegacyStore)
        legacy_root, legacy_path, _ = _profile_cfg("lg", version=4, profile="repository-filtered/v2")
        with pytest.raises(ValueError, match="unsupported"):
            load_service_config(legacy_path)
        assert not legacy_root.exists()
    finally:
        for root in created_roots:
            shutil.rmtree(root, ignore_errors=True)
