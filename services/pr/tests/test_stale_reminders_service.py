"""Service configuration and HTTP master federation tests for native stale-PR reminders."""

from __future__ import annotations

from pathlib import Path
import sys
import threading
from typing import Any

import pytest

from agent_pull_requests.master_federation import MasterClient, MasterConfig
from agent_pull_requests_service.http_master import HttpMasterConfig, HttpMasterServer
from agent_pull_requests_service.local_config import LocalHostConfig
from agent_pull_requests_service.repository_config import RepositoryConfig


def _selection(root: Path) -> dict[str, Any]:
    return {
        "protocol": "agent-pull-requests.repository-cache/v1",
        "socket": str(root / "local.sock"),
        "peers": [{"uid": 1000, "principal": "reader"}],
        "repositories": [{
            "target": "repo",
            "identity": {
                "namespace": "test",
                "provider": "github",
                "endpoint": "https://github.com",
                "account": "reader",
                "repo": "owner/repo",
            },
            "prefix": [sys.executable],
            "credential_command": [sys.executable, "-m", "observe_cred"],
            "source_config": str(root / "native.yaml"),
        }],
        "bindings": [{"principal": "reader", "target": "repo", "consumer": "consumer"}],
    }


@pytest.mark.skipif(sys.platform != "linux", reason="Linux peer credential profile")
def test_repository_config_parses_stale_reminders_and_requires_separate_comment_credential(
    tmp_path: Path,
) -> None:
    root = tmp_path / "state"
    raw = _selection(root)
    raw["repositories"][0]["stale_reminders"] = {
        "thresholds": ["1d", "3d", "7d"],
        "exclude_authors": ["MaintainerOne"],
        "not_before": 1_765_000_000,
        "comments": {
            "enabled": True,
            "dry_run": True,
            "credential_command": [sys.executable, "-m", "comment_write_cred"],
        },
    }
    parsed = RepositoryConfig.parse(raw, "test", root)
    assert len(parsed.stale_reminders) == 1
    _key, target_cfg = parsed.stale_reminders[0]
    assert target_cfg.policy.thresholds == (("1d", 86_400), ("3d", 259_200), ("7d", 604_800))
    assert target_cfg.policy.exclude_authors == ("maintainerone",)
    assert target_cfg.comments.enabled is True
    assert target_cfg.comments.dry_run is True

    # Missing separate credential_command when comments.enabled=True must fail closed.
    raw["repositories"][0]["stale_reminders"]["comments"] = {"enabled": True}
    with pytest.raises(ValueError, match="separate credential_command"):
        RepositoryConfig.parse(raw, "test", root)

    # LocalHostConfig requires reviewer_actions=True and top-level stale_reminders_storage=True.
    raw["repositories"][0]["stale_reminders"] = {"thresholds": ["1d"]}
    host_doc = {
        "schema": "agent-pull-requests.service",
        "version": 2,
        "profile": "repository-local/v1",
        "root": str(root),
        "namespace": "test",
        "reviewer_actions": False,
        "stale_reminders_storage": True,
        "repository_cache": raw,
    }
    with pytest.raises(ValueError, match="reviewer_actions"):
        LocalHostConfig.parse(host_doc)

    host_doc["reviewer_actions"] = True
    host_doc["stale_reminders_storage"] = False
    with pytest.raises(ValueError, match="stale_reminders_storage"):
        LocalHostConfig.parse(host_doc)

    # Enable reminders, provision state root, then restart with per-repo stale_reminders removed
    # while keeping stale_reminders_storage=True: adopted format remains cleanly readable!
    host_doc["stale_reminders_storage"] = True
    local_cfg = LocalHostConfig.parse(host_doc)
    assert len(local_cfg.repositories.stale_reminders) == 1
    local_cfg.provision()

    raw_disabled = _selection(root)
    host_disabled = {**host_doc, "repository_cache": raw_disabled}
    restarted = LocalHostConfig.parse(host_disabled)
    assert restarted.repositories.stale_reminders == ()
    assert restarted.stale_reminders_storage is True
    # Store opens existing state root without error after disabling per-repo reminder production.
    restarted.store().observation_targets(expires_at=2_000_000_000)


class _FakeReader:
    def __init__(self) -> None:
        self.deadline: float | None = None
        self.seen: list[tuple[str, dict[str, Any]]] = []

    def capabilities(self) -> dict[str, Any]:
        return {
            "protocol": "agent-pull-requests.repository-cache/v1",
            "namespace": "test",
            "repository_key": "k" * 64,
            "target": "repo",
            "continuing": True,
            "identity": {
                "namespace": "test",
                "provider": "github",
                "endpoint": "https://github.com",
                "account": "reader",
                "repo": "owner/repo",
            },
            "author_exclusions": {
                "protocol": "agent-pull-requests.author-exclusions/v1",
                "max_authors": 64,
                "operations": ["query", "worklists", "next-actions", "stale-reminders", "subscribe"],
            },
            "stale_reminders": {
                "protocol": "agent-pull-requests.stale-reminders/v1",
                "marker_protocol": "agent-pull-requests:stale-reminder/v1",
                "operation": "stale-reminders",
                "event_kind": "stale_reminder_due",
                "effects": "none",
                "forge_reads": False,
                "storage": "repository_activity_version:1",
            },
        }

    def request(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.seen.append((operation, dict(payload)))
        return {
            "protocol": "agent-pull-requests.stale-reminders/v1",
            "coverage": "complete",
            "counts": {"due": 1, "skipped": 0, "total": 1},
            "due": [{"pr": 7, "milestone": "1d", "author": "alice"}],
            "skipped": [],
        }


def test_http_master_federates_stale_reminders_query_to_master_client() -> None:
    reader = _FakeReader()
    server = HttpMasterServer(
        HttpMasterConfig(
            namespace="test",
            targets=("repo",),
            host="127.0.0.1",
            port=0,
            require_capability=False,
        ),
        lambda _target: reader,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = MasterClient(MasterConfig(url=server.url, targets={"owner/repo": "repo"}))
        result = client.stale_reminders("repo", {"thresholds": ["1d", "3d"], "exclude_authors": ["bob"]})
        assert result["protocol"] == "agent-pull-requests.stale-reminders/v1"
        assert result["due"] == [{"pr": 7, "milestone": "1d", "author": "alice"}]
        assert reader.seen == [("stale-reminders", {"thresholds": ["1d", "3d"], "exclude_authors": ["bob"]})]
    finally:
        server.close()
        thread.join(timeout=5)
