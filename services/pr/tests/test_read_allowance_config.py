"""Validate read allowance across the roster before writing owner state."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests.read_allowance import PROTOCOL, REBUILD_CURSOR
from agent_pull_requests_service.repository_config import RepositoryConfig

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="local repository socket uses Linux")


@pytest.mark.parametrize(
    ("sizes", "socket", "reason", "credential_args"),
    [
        ((2, None), "local.sock", "agree on read allowance", ()),
        ((2, 3), "local.sock", "agree on read allowance", ()),
        ((2, 2), REBUILD_CURSOR, "collides with the rebuild cursor", ()),
        ((2, 2), "local.sock", "scheduler supplies", ("--read-class", "watch")),
        ((2, 2), "local.sock", "scheduler supplies", ("--preview",)),
        ((2, 2), "local.sock", "scheduler supplies", ("--preview=true",)),
        ((2, 2), "local.sock", None, ()),
    ],
)
def test_read_allowance_config_is_validated_as_one_roster(
    sizes: tuple[int, int | None], socket: str, reason: str | None, credential_args: tuple[str, ...],
) -> None:
    root = Path("/fixture")
    repositories: list[dict[str, Any]] = []
    for index, size in enumerate(sizes):
        repo: dict[str, Any] = {
            "target": f"repo-{index}",
            "identity": {
                "namespace": "fixture", "provider": "gitea", "endpoint": "https://forge.invalid",
                "account": "reader", "repo": f"fixture/repo-{index}",
            },
            "prefix": [sys.executable],
            "credential_command": [sys.executable, *credential_args],
            "source_config": "/fixture/source.json",
        }
        if size is not None:
            repo["read_allowance"] = {"protocol": PROTOCOL, "rebuild_batch_size": size}
        repositories.append(repo)
    document = {
        "protocol": "agent-pull-requests.repository-cache/v1",
        "socket": str(root / socket),
        "repositories": repositories,
        "peers": [{"uid": 1001, "principal": "reader"}],
        "bindings": [{"principal": "reader", "target": "repo-0", "consumer": "test"}],
    }
    if reason is None:
        assert len(RepositoryConfig.parse(document, "fixture", root).observations) == 2
    else:
        with pytest.raises(ValueError, match=reason):
            RepositoryConfig.parse(document, "fixture", root)
