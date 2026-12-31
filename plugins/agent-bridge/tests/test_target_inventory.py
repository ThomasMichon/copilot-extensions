"""The target projection is a union, never a managed-record inner join."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agent_bridge import worktree_native_resume
from agent_bridge.session_status import SessionStatus
from agent_bridge.routes import worktree_refresh, worktrees
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_manager import Session, SessionManager
from test_worktree_metadata import metadata_boundary as metadata_boundary  # noqa: F401
from test_worktree_native_resume import boundary as boundary  # noqa: F401

pytestmark = pytest.mark.contract("agent_bridge.target_inventory")


def archive_roster(*records: dict[str, Any], current: bool = True) -> str:
    return json.dumps({
        "version": 1,
        "contract_version": 1,
        "ok": True,
        "worktrees": [{"status": "archived", **record} for record in records],
        "projection": {
            "quality": "current" if current else "advisory",
            "observed_at": time.time(),
        },
        "availability": None if current else {"status": "advisory", "reason": "fixture"},
    })


def archive_record(worktree_id: str, *session_ids: str) -> str:
    return json.dumps({
        "version": 1,
        "ok": True,
        "worktree": {
            "id": worktree_id,
            "status": "archived",
            "path": f"/work/{worktree_id}",
            "sessions_indexed": True,
            "session_count": len(session_ids),
            "session_ids": list(session_ids),
            "last_session_id": session_ids[-1] if session_ids else None,
        },
    })


@pytest.mark.asyncio
@pytest.mark.parametrize(("live", "archived"), [(False, True), (None, False), (True, False)])
async def test_explicit_archives_read_retained_sessions_from_worktree_owner(
    monkeypatch: pytest.MonkeyPatch,
    live: bool | None,
    archived: bool,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import project_bridges

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(agents={"owner": config}, inventory_sources={})
    calls: list[list[str]] = []

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], *,
        local_only: bool, timeout: float, **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        calls.append(args)
        if args[0] == "list":
            return archive_roster({
                "id": "removed-workspace", "path": "/work/removed-workspace",
                "session_lock_live": live,
                "live_session_ids": ["native-retained"] if live else [],
            }), None
        assert args == ["record", "--worktree-id", "removed-workspace", "--json"]
        return archive_record("removed-workspace", "native-retained"), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(
        resolver, local_only=False,
    )
    assert source == {"availability": "available", "reason": None}
    assert calls == [
        ["list", "--json", "--passive", "--all"],
        ["record", "--worktree-id", "removed-workspace", "--json"],
    ]
    assert [target["kind"] for target in targets] == ["managed"]
    history = targets[0]["session"]
    assert history["acp_session_id"] is None
    assert history["durable_session_id"] == "native-retained"
    assert history["worktree_id"] == "removed-workspace"
    assert history["session_live"] is None
    assert history["read_only"] is True
    report = project_bridges(
        targets,
        {
            "managed": {"availability": "available"},
            "session_host": {"availability": "available"},
            "extension": {"availability": "available"},
            "worktrees": {"completeness": "complete", "freshness": "fresh"},
            "archived_history": source,
        },
        project="demo",
        include_retained_managed=True,
        include_archived=True,
    )
    (row,) = report["bridges"]
    assert row["session_id"] == "native-retained"
    assert row["archived"] is archived


@pytest.mark.asyncio
async def test_archive_includes_finalized_history_without_reading_active_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(agents={"owner": config}, inventory_sources={})
    record_reads: list[str] = []
    records = [
        {"id": status, "status": status, "session_lock_live": False}
        for status in ("archived", "finalized", "active")
    ]

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], *,
        local_only: bool, timeout: float, **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        if args[0] == "list":
            selected = records
            if "--tracking-status" in args:
                status = args[args.index("--tracking-status") + 1]
                selected = [record for record in records if record["status"] == status]
            return archive_roster(*selected), None
        worktree_id = args[2]
        assert worktree_id in {"archived", "finalized"}
        record_reads.append(worktree_id)
        document = json.loads(archive_record(worktree_id, f"native-{worktree_id}"))
        document["worktree"]["status"] = worktree_id
        return json.dumps(document), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(
        resolver, local_only=True, project="demo",
    )
    assert source == {"availability": "available", "reason": None}
    assert [target["handle"] for target in targets] == ["native-archived", "native-finalized"]
    assert sorted(record_reads) == ["archived", "finalized"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [None, "future-state"])
async def test_archive_reports_unknown_worktree_status_as_incomplete(
    monkeypatch: pytest.MonkeyPatch, status: str | None,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(agents={"owner": config}, inventory_sources={})

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], *,
        local_only: bool, timeout: float, **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        assert args[0] == "list"
        return archive_roster({"id": "unknown", "status": status}), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(
        resolver, local_only=True, project="demo",
    )
    assert targets == []
    assert source == {"availability": "unavailable", "reason": "owner_read_incomplete"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", [
        "unavailable", "partial_list", "partial_record", "unindexed", "version", "invalid_status",
    ],
)
async def test_unavailable_archive_owner_is_reported_as_incomplete(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(agents={"owner": config}, inventory_sources={})

    async def unavailable(
        _name: Any, _config: Any, _resolver: Any, args: list[str], *,
        local_only: bool, timeout: float, **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        if failure == "unavailable":
            return None, "unavailable"
        if args[0] == "list":
            result = json.loads(archive_roster({"id": "removed-workspace"}))
            if failure == "partial_list":
                result["complete"] = False
            if failure == "version":
                result["version"] = 2
            return json.dumps(result), None
        if failure == "unindexed":
            return json.dumps({
                "ok": True, "worktree": {
                    "id": "removed-workspace", "status": "archived",
                    "sessions_indexed": False, "session_ids": None,
                },
            }), None
        if failure == "invalid_status":
            result = json.loads(archive_record("removed-workspace", "native-retained"))
            result["worktree"]["status"] = []
            return json.dumps(result), None
        return json.dumps({"ok": False, "error": "incomplete"}), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", unavailable)
    targets, source = await target_inventory._archived_history_targets(
        resolver, local_only=False,
    )
    assert targets == []
    assert source == {"availability": "unavailable", "reason": "owner_read_incomplete"}


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [True, False])
@pytest.mark.parametrize("local_only", [True, False])
async def test_archive_lookup_reaches_owner_from_bridge_api(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch, available: bool, local_only: bool,
) -> None:
    from fastapi import FastAPI
    import httpx

    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.session_host import registered_inventory

    bound = metadata_boundary
    resolver = SimpleNamespace(
        agents={
            "example": AgentConfig(
                name="example", project="example-project", worktree_discovery=True,
            ),
            "unrelated": AgentConfig(
                name="unrelated", project="other-project", worktree_discovery=True,
            ),
        },
        inventory_sources={},
        _local_machine=SimpleNamespace(key="fixture-machine"),
    )
    calls: list[tuple[str, list[str]]] = []

    async def owner(
        name: str, _config: Any, _resolver: Any, args: list[str], *,
        local_only: bool, timeout: float, **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        calls.append((name, args))
        if not available:
            return None, "unavailable"
        if args[0] == "list":
            return archive_roster({
                "id": "removed-workspace", "path": "/work/removed-workspace",
                "session_lock_live": False,
            }), None
        assert args == ["record", "--worktree-id", "removed-workspace", "--json"]
        return archive_record("removed-workspace", "native-retained"), None

    from agent_bridge.inventory_freshness import Snapshot

    async def hosts(_state: Any) -> tuple[list[dict[str, Any]], dict[str, Any], Snapshot]:
        evidence = {"availability": "available"}
        timing = Snapshot(30.0)
        timing.finish(evidence)
        return [], evidence, timing

    monkeypatch.setattr(target_inventory, "_read_archive_owner", owner)
    monkeypatch.setattr(registered_inventory, "observe_registered_hosts", hosts)
    app = FastAPI()
    app.state.session_manager = bound.manager
    app.state.resolver = resolver
    app.state.worktree_discovery_cache = bound.request.app.state.worktree_discovery_cache
    app.include_router(worktree_native_resume.router)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture",
    ) as api:
        scope = {"project": "example-project", "local_only": str(local_only).lower()}
        ordinary = await api.get("/api/v1/bridges", params=scope)
        assert ordinary.status_code == 200
        assert "archived_history" not in ordinary.json()["sources"]
        assert not calls
        response = await api.get(
            "/api/v1/bridges", params={**scope, "archived": "true"},
        )

    assert response.status_code == 200
    report = response.json()
    assert report["archive_version"] == 1
    assert report["sources"]["archived_history"]["availability"] == (
        "available" if available else "unavailable"
    )
    assert calls[0] == (
        "example", ["list", "--json", "--passive", "--all"],
    )
    assert all(name == "example" for name, _args in calls)
    if available:
        assert len(calls) == 2
        (row,) = [row for row in report["bridges"] if row["worktree_id"] == "removed-workspace"]
        assert row["session_id"] == "native-retained"
        assert row["machine"] == "fixture-machine"
        assert row["archived"] is True
    else:
        assert report["complete"] is False
    bound.manager.start_session.assert_not_called()
    bound.manager.resume_session.assert_not_called()


@pytest.mark.asyncio
async def test_stale_archive_roster_preserves_history_without_claiming_liveness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import project_bridges

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(agents={"owner": config}, inventory_sources={})

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], *,
        local_only: bool, timeout: float, **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        if args[0] == "list":
            return archive_roster(
                {"id": "removed-workspace", "session_lock_live": False}, current=False,
            ), None
        return archive_record("removed-workspace", "native-retained"), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(
        resolver, local_only=False, project="demo",
    )
    assert source == {"availability": "unavailable", "reason": "owner_read_incomplete"}
    report = project_bridges(
        targets, {"archived_history": source}, project="demo", include_archived=True,
    )
    (row,) = report["bridges"]
    assert row["session_id"] == "native-retained"
    assert row["live"] is None
    assert row["archived"] is False
    assert report["complete"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("expires", ["before_read", "during_read", "before_projection"])
@pytest.mark.parametrize("with_history", [True, False])
async def test_archive_observation_keeps_its_original_expiry(
    monkeypatch: pytest.MonkeyPatch, expires: str, with_history: bool,
) -> None:
    from agent_bridge import bridge_observations, target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import project_bridges
    from agent_bridge.routes import worktree_refresh

    now = [100.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1000.0)
    monkeypatch.setattr(worktree_refresh, "time", clock)
    monkeypatch.setattr(target_inventory, "time", clock)
    monkeypatch.setattr(bridge_observations, "time", clock)
    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(agents={"owner": config}, inventory_sources={})

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        if args[0] == "list":
            document = json.loads(archive_roster(*(
                [{"id": "removed", "session_lock_live": False}] if with_history else []
            )))
            document["projection"]["observed_at"] = 900.0 if expires == "before_read" else 999.0
            return json.dumps(document), None
        if expires == "during_read":
            now[0] = 129.5
        return archive_record("removed", "native-retained"), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(resolver, local_only=True)
    if expires == "before_projection" or (not with_history and expires == "during_read"):
        now[0] = 129.5
    report = project_bridges(
        targets, {"archived_history": source}, project="demo", include_archived=True,
    )
    assert report["sources"]["archived_history"] == {
        "availability": "unavailable", "reason": "owner_read_incomplete",
    }
    assert report["complete"] is False
    if with_history:
        (row,) = report["bridges"]
        assert row["session_id"] == "native-retained"
        assert row["live"] is None and row["archived"] is False
    else:
        assert report["bridges"] == []
    assert "valid_until" not in json.dumps(report)


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_identity", [True, False])
async def test_archive_uses_versioned_execution_machine_without_guessing(
    monkeypatch: pytest.MonkeyPatch, valid_identity: bool,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import project_bridges

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(
        agents={"owner": config}, inventory_sources={},
        _local_machine=SimpleNamespace(key="fallback-host"),
    )

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        if args[0] == "list":
            return archive_roster({
                "id": "removed", "machine": "physical-host", "session_lock_live": False,
            }), None
        document = json.loads(archive_record("removed", "native-retained"))
        document["worktree"].update({
            "machine_identity_version": 1,
            "machine": "physical-host", "environment": "wsl", "platform": "wsl",
            **({"execution_machine": "execution-slot"} if valid_identity else {}),
        })
        return json.dumps(document), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(resolver, local_only=True)
    report = project_bridges(targets, {"archived_history": source}, include_archived=True)
    (row,) = report["bridges"]
    assert row["machine"] == ("execution-slot" if valid_identity else None)
    assert row["session_id"] == "native-retained"
    assert row["live"] is (False if valid_identity else None)
    assert report["complete"] is valid_identity


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [True, False])
async def test_archive_marker_survives_join_with_cached_workspace(
    monkeypatch: pytest.MonkeyPatch, live: bool,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import project_bridges

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(
        agents={"owner": config}, inventory_sources={},
        _local_machine=SimpleNamespace(key="fixture-machine"),
    )

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        if args[0] == "list":
            return archive_roster({"id": "removed", "session_lock_live": False}), None
        return archive_record("removed", "native-retained"), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(resolver, local_only=True)
    workspace = {
        "kind": "worktree", "handle": "removed", "project": "demo",
        "worktree": {
            "id": "removed", "kind": "worktree", "machine": "fixture-machine",
            "path": "/work/removed", "session_lock_live": live,
            "last_session_id": "native-retained",
            "live_session_ids": ["native-retained"] if live else [],
        },
        "observation": {"freshness": "fresh", "completeness": "complete"},
    }
    report = project_bridges(
        [workspace, *targets], {"archived_history": source}, include_archived=True,
    )
    (row,) = report["bridges"]
    assert row["live"] is live and row["archived"] is (not live)
    assert "archive_record" not in workspace["worktree"]


@pytest.mark.asyncio
async def test_archive_handles_distinct_legacy_asyncio_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig

    class LegacyTimeoutError(Exception):
        pass

    async def timeout_read(awaitable: Any, **_kwargs: Any) -> Any:
        awaitable.close()
        raise LegacyTimeoutError

    monkeypatch.setattr(asyncio, "TimeoutError", LegacyTimeoutError)
    monkeypatch.setattr(asyncio, "wait_for", timeout_read)
    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    targets, source = await target_inventory._archived_history_targets(
        SimpleNamespace(agents={"owner": config}, inventory_sources={}), local_only=True,
    )
    assert targets == []
    assert source == {"availability": "unavailable", "reason": "owner_read_timeout"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("include_workspace", "include_registration", "include_managed"),
    [(False, True, False), (True, True, False), (True, False, False), (True, True, True)],
)
async def test_archive_keeps_distinct_native_conversations_in_one_worktree(
    monkeypatch: pytest.MonkeyPatch,
    include_workspace: bool,
    include_registration: bool,
    include_managed: bool,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import BridgeSelectionError, project_bridges, select_bridge

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(
        agents={"owner": config}, inventory_sources={},
        _local_machine=SimpleNamespace(key="fixture-machine"),
    )

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], *,
        local_only: bool, timeout: float, **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        if args[0] == "list":
            return archive_roster({
                "id": "removed-workspace", "session_lock_live": True,
                "live_session_ids": ["native-new"],
            }), None
        return archive_record("removed-workspace", "native-old", "native-new"), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(
        resolver, local_only=False, project="demo",
    )
    registration = {
        "kind": "live",
        "handle": "native-new",
        "sources": ["extension"],
        "registration": {
            "session_id": "native-new", "repo": "demo", "machine": "fixture-machine",
            "worktree_id": "removed-workspace", "cwd": "/work/removed-workspace",
            "status": "live",
        },
    }
    workspace = {
        "kind": "worktree",
        "handle": "removed-workspace",
        "worktree": {
            "id": "removed-workspace",
            "project": "demo",
            "machine": "fixture-machine",
            "path": "/work/removed-workspace",
            "last_session_id": "native-old",
            "session_lock_live": True,
            "live_session_ids": ["native-new"],
        },
        "observation": {"freshness": "fresh", "completeness": "complete"},
    }
    managed = {
        "kind": "managed",
        "handle": "managed-old",
        "sources": ["managed"],
        "session": {
            "session_id": "managed-old",
            "acp_session_id": "native-old",
            "durable_session_id": "native-old",
            "worktree_id": "removed-workspace",
            "project": "demo",
            "machine": "fixture-machine",
            "target_dir": "/work/removed-workspace",
            "status": "stopped",
        },
    }
    report = project_bridges(
        [
            *([workspace] if include_workspace else []),
            *([managed] if include_managed else []),
            *([registration] if include_registration else []),
            *targets,
        ],
        {"archived_history": source, "extension": {"availability": "available"}},
        project="demo", include_archived=True,
    )
    assert len(report["bridges"]) == 2
    old = select_bridge(report, "native-old")["bridge"]
    new = select_bridge(report, "native-new")["bridge"]
    assert (old["live"], old["archived"]) == (False, True)
    assert (new["live"], new["archived"]) == (True, False)
    assert old["activity_reason"] == "session-replaced"
    assert new["control"] == ("registered" if include_registration else "unavailable")
    if include_managed:
        assert select_bridge(report, "managed-old")["bridge"]["session_id"] == "native-old"
    with pytest.raises(BridgeSelectionError) as error:
        select_bridge(report, "removed-workspace")
    assert error.value.status == 409


def _headless_workspace() -> dict[str, Any]:
    return {
        "kind": "worktree",
        "handle": "retained",
        "sources": ["worktrees"],
        "worktree": {
            "id": "retained", "project": "demo", "machine": "fixture-machine",
            "path": "/work/retained", "session_count": 2,
            "last_session_id": None, "session_lock_live": False, "live_session_ids": [],
        },
        "observation": {"freshness": "fresh", "completeness": "complete"},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("natives", [("native-only",), ("native-old", "native-new")])
async def test_archive_covers_headless_cached_workspace_without_merging_conversations(
    monkeypatch: pytest.MonkeyPatch, natives: tuple[str, ...],
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import project_bridges, select_bridge

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(
        agents={"owner": config}, inventory_sources={},
        _local_machine=SimpleNamespace(key="fixture-machine"),
    )

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        if args[0] == "list":
            return archive_roster({"id": "retained", "session_lock_live": False}), None
        return archive_record("retained", *natives), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(resolver, local_only=True)
    report = project_bridges(
        [_headless_workspace(), *targets], {"archived_history": source},
        project="demo", include_archived=True,
    )
    assert sorted(row["session_id"] for row in report["bridges"]) == sorted(natives)
    assert all(row["archived"] is True for row in report["bridges"])
    if len(natives) == 1:
        assert select_bridge(report, "retained")["bridge"]["session_id"] == "native-only"


@pytest.mark.asyncio
async def test_joined_workspace_evidence_expires_during_archive_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import bridge_observations, target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import project_bridges
    from agent_bridge.routes import worktree_refresh

    now = [100.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1000.0)
    monkeypatch.setattr(worktree_refresh, "time", clock)
    monkeypatch.setattr(target_inventory, "time", clock)
    monkeypatch.setattr(bridge_observations, "time", clock)
    refresh = worktree_refresh.WorktreeRefreshOwner()
    refresh.bind(("fixture",), ["owner"], available=True)
    refresh.published(refresh.epoch, {"owner": None}, observed={"owner": 95.0})
    discovery = refresh.metadata()
    assert discovery["sources"]["owner"]["freshness"] == "fresh"
    app = SimpleNamespace(state=SimpleNamespace())
    monkeypatch.setattr(
        worktrees, "cache_for_app", lambda _app: SimpleNamespace(_refresh=refresh),
    )
    expiring = target_inventory._expiring_discovery(SimpleNamespace(app=app), discovery)
    # The read cannot renew the evidence published before it started.
    refresh.published(refresh.epoch, {"owner": None}, observed={"owner": 129.0})

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(
        agents={"owner": config}, inventory_sources={},
        _local_machine=SimpleNamespace(key="fixture-machine"),
    )

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        if args[0] == "list":
            document = json.loads(archive_roster({"id": "removed", "session_lock_live": False}))
            document["projection"]["observed_at"] = 999.0
            return json.dumps(document), None
        now[0] = 125.5
        return archive_record("removed", "native-retained"), None

    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    targets, source = await target_inventory._archived_history_targets(resolver, local_only=True)
    workspace = {
        "kind": "worktree", "handle": "removed", "project": "demo",
        "worktree": {
            "id": "removed", "kind": "worktree", "machine": "fixture-machine",
            "path": "/work/removed", "session_lock_live": False,
            "last_session_id": "native-retained", "live_session_ids": [],
        },
        "observation": expiring["sources"]["owner"],
    }
    report = project_bridges(
        [workspace, *targets], {"archived_history": source, "worktrees": expiring},
        include_archived=True,
    )
    (row,) = report["bridges"]
    assert row["live"] is None and row["archived"] is False
    assert report["complete"] is False
    assert report["sources"]["worktrees"]["sources"]["owner"]["freshness"] == "stale"
    assert report["sources"]["worktrees"]["freshness"] == "stale"
    assert "valid_until" not in json.dumps(report)


@pytest.mark.asyncio
async def test_archive_resolves_owner_transport_once_for_all_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.routes import worktree_inventory

    config = AgentConfig(
        name="owner", project="demo", host="configured-host", worktree_discovery=True,
    )
    resolutions: list[str] = []

    def resolve(owner: str) -> Any:
        resolutions.append(owner)
        return SimpleNamespace(host="ssh-alias", execution_space_key="fixture", ssh_shell="pwsh")

    resolver = SimpleNamespace(
        agents={"owner": config}, inventory_sources={}, resolve=resolve,
        is_local_transport=lambda _host, **_kwargs: True,
        _is_local_loopback_agent=lambda _config: True,
    )
    ids = ["one", "two", "three"]

    async def local(_project: str, args: list[str], *, timeout: float) -> tuple[str, str]:
        if args[0] == "list":
            return archive_roster(*({"id": wid, "session_lock_live": False} for wid in ids)), ""
        return archive_record(args[2], f"native-{args[2]}"), ""

    monkeypatch.setattr(worktree_inventory, "read", local)
    targets, source = await target_inventory._archived_history_targets(resolver, local_only=True)
    assert source == {"availability": "available", "reason": None}
    assert len(targets) == len(ids)
    assert resolutions == ["owner"]


@pytest.mark.asyncio
async def test_windows_archive_reads_all_records_from_one_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.routes import worktree_inventory

    windows = SimpleNamespace(name="nt")
    monkeypatch.setattr(target_inventory, "os", windows)
    monkeypatch.setattr(worktree_inventory, "os", windows)
    config = AgentConfig(name="owner", project="demo")
    resolver = SimpleNamespace(agents={"owner": config}, inventory_sources={})
    ids = ["one", "two", "three"]
    calls: list[str] = []
    entered, release = threading.Event(), threading.Event()

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if argv[3] == "list":
            raw = archive_roster(*({"id": wid} for wid in ids))
        else:
            wid = argv[5]
            calls.append(wid)
            if wid == ids[0]:
                entered.set()
                assert release.wait(5)
            raw = archive_record(wid, f"native-{wid}")
        kwargs["on_settled"]()
        return subprocess.CompletedProcess(argv, 0, raw.encode(), b"")

    monkeypatch.setattr(worktree_inventory, "run_caller_owned", run)
    token = worktree_inventory._CRAWL_SELECTION.set((("owner",), {}))
    try:
        inventory = asyncio.create_task(
            target_inventory._archived_history_targets(resolver, local_only=True),
        )
    finally:
        worktree_inventory._CRAWL_SELECTION.reset(token)
    try:
        assert await asyncio.to_thread(entered.wait, 2)
    finally:
        release.set()
        targets, source = await asyncio.wait_for(inventory, timeout=5)

    assert calls == ids
    assert [row["handle"] for row in targets] == [f"native-{wid}" for wid in ids]
    assert source == {"availability": "available", "reason": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "local_only", "expected"),
    [
        ("direct", True, "local"),
        ("loopback", True, "local"),
        ("remote", False, "remote"),
        ("remote", True, "refused"),
    ],
)
async def test_archive_owner_uses_contained_transport(
    monkeypatch: pytest.MonkeyPatch, mode: str, local_only: bool, expected: str,
) -> None:
    from agent_bridge import local_cache_refresh, target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.routes import worktree_inventory
    from agent_bridge.worktree_owner_operation import owner_ssh_command

    config = AgentConfig(
        name="owner", project="demo", host=None if mode == "direct" else "configured-host",
    )
    target = SimpleNamespace(host="ssh-alias", execution_space_key="fixture", ssh_shell="pwsh")
    resolver = SimpleNamespace(
        resolve=lambda _owner: target,
        is_local_transport=lambda _host, **_kwargs: mode == "loopback",
    )
    calls: list[tuple[str, Any]] = []

    async def local(project: str, args: list[str], *, timeout: float) -> tuple[str, str]:
        calls.append(("local", (project, args, timeout)))
        return '{"worktrees":[]}', ""

    async def remote(
        argv: list[str], *, timeout: float, retire_group: bool,
    ) -> Any:
        calls.append(("remote", (argv, timeout, retire_group)))
        return SimpleNamespace(status="completed", returncode=0, stdout='{"worktrees":[]}')

    monkeypatch.setattr(worktree_inventory, "read", local)
    monkeypatch.setattr(local_cache_refresh, "_run_bounded_result", remote)
    args = ["list", "--json"]
    raw, error = await target_inventory._read_archive_owner(
        "owner", config, resolver, args, local_only=local_only, timeout=2.0,
    )
    if expected == "refused":
        assert (raw, error, calls) == (None, "unavailable", [])
    else:
        assert (raw, error) == ('{"worktrees":[]}', None)
        assert calls[0][0] == expected
        if expected == "local":
            assert calls[0][1] == ("demo", args, 2.0)
        else:
            argv, timeout, retire_group = calls[0][1]
            assert argv == [
                "ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", "-T",
                "ssh-alias", owner_ssh_command("demo", args, "pwsh"),
            ]
            assert timeout == 2.0
            assert retire_group is True


@pytest.mark.asyncio
@pytest.mark.parametrize("windows_local", [False, True])
async def test_archive_reads_share_deadline_and_preserve_partial_results(
    monkeypatch: pytest.MonkeyPatch, windows_local: bool,
) -> None:
    from agent_bridge import target_inventory
    from agent_bridge.agent_registry import AgentConfig

    config = AgentConfig(name="owner", project="demo", worktree_discovery=True)
    resolver = SimpleNamespace(agents={"owner": config}, inventory_sources={})
    active = peak = 0
    cancelled = False
    records = ["slow", *(f"fast-{index}" for index in range(6))]
    if windows_local:
        # A first completed record survives the next read using up the budget.
        records[0], records[1] = records[1], records[0]
    monkeypatch.setattr(target_inventory, "os", SimpleNamespace(name="nt" if windows_local else "posix"))
    attempted: list[str] = []

    async def read_owner(
        _name: Any, _config: Any, _resolver: Any, args: list[str], *,
        local_only: bool, timeout: float, **_kwargs: Any,
    ) -> tuple[str | None, str | None]:
        nonlocal active, peak, cancelled
        if args[0] == "list":
            return archive_roster(*({"id": wid} for wid in records)), None
        attempted.append(args[2])
        active += 1
        peak = max(peak, active)
        try:
            if args[2] == "slow":
                await asyncio.sleep(10)
            else:
                await asyncio.sleep(0.01)
            return archive_record(args[2], f"native-{args[2]}"), None
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            active -= 1

    monkeypatch.setattr(target_inventory, "_ARCHIVE_READ_BUDGET", 0.2)
    monkeypatch.setattr(target_inventory, "_ARCHIVE_READ_CONCURRENCY", 2)
    monkeypatch.setattr(target_inventory, "_read_archive_owner", read_owner)
    started = time.monotonic()
    targets, source = await target_inventory._archived_history_targets(
        resolver, local_only=False, project="demo",
    )
    assert time.monotonic() - started < 2.0
    assert source == {"availability": "unavailable", "reason": "owner_read_timeout"}
    assert any(item["handle"] == "native-fast-0" for item in targets)
    assert peak == (1 if windows_local else 2)
    if windows_local:
        assert attempted == ["fast-0", "slow"]
    assert active == 0
    assert cancelled


@pytest.mark.asyncio
async def test_archive_local_timeout_retires_owned_descendant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
) -> None:
    import os
    import sys

    from agent_bridge import session_lifecycle_cli, target_inventory
    from agent_bridge.agent_registry import AgentConfig

    child = (
        "import pathlib,time;"
        f"root=pathlib.Path({str(tmp_path)!r});"
        "(root/'started').write_text('started');"
        "time.sleep(2);"
        "(root/'escaped').write_text('escaped')"
    )
    parent = (
        "import subprocess,sys,time;"
        f"subprocess.Popen([sys.executable,'-c',{child!r}],"
        "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,"
        "creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0));"
        "time.sleep(10)"
    )
    monkeypatch.setattr(
        session_lifecycle_cli, "_agent_worktrees_launch_prefix",
        lambda **_kwargs: [sys.executable, "-c", parent],
    )
    monkeypatch.setattr(session_lifecycle_cli, "_agent_worktrees_environment", lambda: dict(os.environ))
    config = AgentConfig(name="owner", project="demo")
    raw, error = await target_inventory._read_archive_owner(
        "owner", config, SimpleNamespace(), ["list"], local_only=True, timeout=1.5,
    )
    assert (raw, error) == (None, "timeout")
    assert (tmp_path / "started").exists()
    await asyncio.sleep(2.1)
    assert not (tmp_path / "escaped").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("record_status", ["archived", "finalized"])
async def test_archive_reads_native_identity_from_real_owner_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, record_status: str,
) -> None:
    import os
    from pathlib import Path
    import sys

    import yaml

    from agent_bridge import session_lifecycle_cli, target_inventory
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import project_bridges
    from agent_bridge.routes import worktree_inventory

    root = tmp_path / "owner"
    tracking = root / "state" / "worktrees"
    tracking.mkdir(parents=True)
    record = {
        "worktree_id": "removed-workspace",
        "repo": "fixture",
        "branch": "worktree/fixture",
        "worktree_path": str(root / "removed-workspace"),
        "status": record_status,
        "sessions": [{"session_id": "native-retained", "state": "concluded"}],
    }
    (tracking / "removed-workspace.yaml").write_text(
        yaml.safe_dump(record), encoding="utf-8",
    )
    repository = Path(__file__).resolve().parents[3]
    script = repository / "plugins" / "agent-worktrees" / "tests" / "workspace_owner_fixture.py"
    monkeypatch.setattr(
        session_lifecycle_cli, "_agent_worktrees_launch_prefix",
        lambda **_kwargs: [sys.executable, str(script), str(root)],
    )
    monkeypatch.setattr(session_lifecycle_cli, "_agent_worktrees_environment", lambda: dict(os.environ))
    owner_read = worktree_inventory.read
    calls: list[list[str]] = []

    async def read(project: str, args: list[str], *, timeout: float) -> tuple[str | None, str]:
        calls.append(args)
        if args[0] == "list":
            return archive_roster({
                "id": "removed-workspace", "status": record_status, "session_lock_live": False,
            }), ""
        return await owner_read(project, args, timeout=timeout)

    monkeypatch.setattr(worktree_inventory, "read", read)
    config = AgentConfig(name="owner", project="fixture", worktree_discovery=True)
    resolver = SimpleNamespace(agents={"owner": config}, inventory_sources={})
    targets, source = await target_inventory._archived_history_targets(
        resolver, local_only=True, project="fixture",
    )
    assert source == {"availability": "available", "reason": None}
    assert calls == [
        ["list", "--json", "--passive", "--all"],
        ["record", "--worktree-id", "removed-workspace", "--json"],
    ]
    (row,) = project_bridges(
        targets, {"archived_history": source}, project="fixture", include_archived=True,
    )["bridges"]
    assert row["session_id"] == "native-retained"
    assert row["archived"] is True
    assert not (root / "home" / ".copilot" / "session-state").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("degraded", ["stale", "unavailable"])
@pytest.mark.parametrize("inventory_only", [True, False])
@pytest.mark.parametrize("classify", [True, False])
async def test_cold_passive_owner_retains_scoped_native_identity_without_live_hints(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch, degraded: str,
    inventory_only: bool, classify: bool,
) -> None:
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.bridge_inventory import select_bridge
    from agent_bridge.routes import worktree_inventory
    from fastapi import FastAPI
    import httpx

    bound = metadata_boundary
    source = {"passive": AgentConfig(name="passive", project="example-project")}
    resolver: Any = SimpleNamespace(
        agents={} if inventory_only else source,
        inventory_sources=source if inventory_only else {},
        _local_machine=SimpleNamespace(key="fixture-machine"),
    )
    cache = worktrees.WorktreeDiscoveryCache()
    cache._resolver = resolver
    bound.request.app.state.resolver = resolver
    bound.request.app.state.worktree_discovery_cache = cache
    row = {
        **bound.entry.to_dict(), "machine": "fixture-machine",
        "last_session_id": "native-original", "session_count": 1,
        "session_bound_live": True, "session_lock_live": True,
        "mux_session": True, "mux_clients": 1, "mux_attached": True,
    }
    document: dict[str, Any] = {
        "contract_version": 1,
        "projection": {
            "quality": "current", "observed_at": time.time() - 120,
            "freshness": {"bound_s": 90, "refreshed_age_s": 120},
        },
        "worktrees": [row],
    }
    if degraded == "unavailable":
        document["availability"] = {"status": "stale", "reason": "cleanup pending"}
    reads: list[tuple[str, list[str]]] = []

    async def read(project: str, args: list[str], **_kwargs: Any) -> tuple[str, str]:
        reads.append((project, args))
        expected = ["list", "--json", "--passive" if inventory_only else "--mux-details"]
        if classify and not inventory_only:
            expected.append("--classify")
        assert project == "example-project" and args == expected
        return json.dumps(document), ""

    monkeypatch.setattr(worktree_inventory, "read", read)
    monkeypatch.setattr(worktrees, "_run_local_ex", read)
    bound.db.register_live_session(
        "native-original", machine=None, cwd=bound.entry.path, worktree_id=None,
        repo=None, branch=None, pid=None, role=None, now=time.time(),
    )
    try:
        cache._sync_sources(resolver)
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=classify)
        app = FastAPI()
        app.state.session_manager = bound.manager
        app.state.resolver = resolver
        app.state.worktree_discovery_cache = cache
        app.include_router(worktree_native_resume.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://fixture",
        ) as api:
            response = await api.get("/api/v1/bridges", params={"project": "example-project"})
        assert response.status_code == 200
        report = response.json()
        for selector in (bound.entry.id, "native-original"):
            selected = select_bridge(report, selector)
            assert selected["bridge"]["registered_session_id"] == "native-original"
            assert selected["bridge"]["worktree_id"] == bound.entry.id
            assert selected["bridge"]["machine"] == "fixture-machine"
            assert selected["bridge"]["route"]["handle"] == "native-original"
            assert selected["bridge"]["hosting"] == "mux"
            assert selected["complete"] is False
        evidence = report["sources"]["worktrees"]["sources"]["passive"]
        assert evidence["completeness"] == "incomplete"
        assert evidence["freshness"] != "fresh"
        assert len(reads) == 1
        document["worktrees"] = [{
            **row, "id": "later-workspace", "path": row["path"] + "-later",
            "last_session_id": "later-native",
        }]
        await cache._do_crawl(resolver, epoch=cache._refresh.epoch, classify=classify)
        retained = await worktree_native_resume.list_bridges(
            bound.request, project="example-project",
        )
        later = select_bridge(retained, "later-workspace")["bridge"]
        assert later["session_id"] == "later-native"
        assert later["live"] is None
        assert later["status"] == "retained"
        assert later["control"] == "unavailable"
        assert later["control_reason"] == "liveness_unknown"
        later_evidence = retained["sources"]["worktrees"]["sources"]["passive"]
        assert later_evidence["generation"] == 0
        assert later_evidence["completeness"] == "incomplete"
        assert not bound.calls
        bound.manager.start_session.assert_not_called()
        bound.manager.resume_session.assert_not_called()
    finally:
        await cache.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("inventory_only", [True, False])
async def test_passive_degraded_rows_do_not_replace_a_good_snapshot_or_complete_a_refresh(
    monkeypatch: pytest.MonkeyPatch, inventory_only: bool,
) -> None:
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.routes import worktree_inventory

    cache = worktrees.WorktreeDiscoveryCache()
    sources = {"passive": AgentConfig(name="passive", project="sample")}
    resolver: Any = SimpleNamespace(
        agents={} if inventory_only else sources,
        inventory_sources=sources if inventory_only else {},
    )
    cache._resolver = resolver
    body: dict[str, Any] = {
        "contract_version": 1,
        "projection": {"quality": "current", "observed_at": time.time() - 12},
        "worktrees": [{"id": "good"}],
    }

    async def source(*_args: Any, **_kwargs: Any) -> tuple[str, str]:
        return json.dumps(body), ""

    monkeypatch.setattr(worktree_inventory, "read", source)
    monkeypatch.setattr(worktrees, "_run_local_ex", source)
    try:
        await cache.crawl(resolver)
        before = cache._refresh.metadata()["sources"]["passive"]
        body["worktrees"] = [{"id": "stale-replacement"}]
        body["availability"] = {"status": "stale", "reason": "cleanup pending"}
        await cache.crawl(resolver)
        after = cache._refresh.metadata()["sources"]["passive"]
        assert cache.get_all()["passive"][0].id == "good"
        assert after["generation"] == before["generation"]
        assert after["age_seconds"] >= before["age_seconds"]
        assert after["completeness"] == "incomplete"
        assert after["freshness"] == "stale"
        assert after["diagnostic"] == "source-degraded"
        assert (await cache.refresh_live())["outcome"] == "partial"
        assert cache.get_all()["passive"][0].id == "good"
    finally:
        await cache.stop()


@pytest.mark.asyncio
async def test_plain_listing_recrawls_a_stale_source_in_the_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.agent_registry import AgentConfig

    cache = worktrees.WorktreeDiscoveryCache()
    resolver: Any = SimpleNamespace(
        agents={"local": AgentConfig(name="local", project="sample")}, inventory_sources={},
    )
    cache._resolver = resolver
    app = SimpleNamespace(state=SimpleNamespace(
        worktree_discovery_cache=cache, resolver=resolver, session_manager=None,
    ))
    request: Any = SimpleNamespace(app=app)
    body: dict[str, Any] = {"error": "timed out waiting for current roster"}
    reads = 0
    release = asyncio.Event()

    async def source(*_args: Any, **_kwargs: Any) -> tuple[str, str]:
        nonlocal reads
        reads += 1
        if "worktrees" in body:
            await release.wait()
        return json.dumps(body), ""

    monkeypatch.setattr(worktrees, "_run_local_ex", source)
    monkeypatch.setattr(worktree_refresh, "RETRY_SECONDS", 0.0)
    try:
        await cache.crawl(resolver)
        assert cache._refresh.metadata()["sources"]["local"]["diagnostic"] is not None
        cache._cache = {"other": []}
        body = {"worktrees": [{"id": "recovered"}]}
        first = reads
        listing = await asyncio.wait_for(
            worktrees.list_worktrees(request, render=False, refresh=False), timeout=5,
        )
        assert "local" not in listing["groups"]
        for _ in range(100):
            if reads > first:
                break
            await asyncio.sleep(0.01)
        assert reads > first
        release.set()
        for _ in range(100):
            if cache._cache.get("local"):
                break
            await asyncio.sleep(0.01)
        assert [entry.id for entry in cache.get_all()["local"]] == ["recovered"]
    finally:
        release.set()
        await cache.stop()


@pytest.mark.asyncio
async def test_first_target_lookup_and_restart_after_index_loss(metadata_boundary: Any, tmp_path: Any) -> None:
    from agent_bridge.client import BridgeClientError
    from agent_bridge.target_resolution_cli import resolve_workspace

    root = tmp_path / "new-hosts"
    state = metadata_boundary.request.app.state
    for restarting in (False, True):
        state.session_manager = SessionManager(metadata_boundary.db, session_host_state_dir=str(root))
        observed = await worktree_native_resume.list_targets(metadata_boundary.request)
        client = SimpleNamespace(list_targets=lambda: observed)
        if restarting:
            assert observed["sources"]["session_host"]["reason"] == "inventory_missing"
            with pytest.raises(BridgeClientError) as refused:
                resolve_workspace(client, "new-project")
            assert refused.value.status == 503
            assert not (root / "index.json").exists()
        else:
            assert observed["sources"]["session_host"]["availability"] == "available"
            assert resolve_workspace(client, "new-project") is None
            (root / "index.json").unlink()


@pytest.mark.asyncio
async def test_union_keeps_registration_only_and_every_workspace_without_hydrating(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    second = replace(bound.entry, machine="other-machine", path=bound.entry.path + "-other")
    cache._cache = {"example": [bound.entry], "other": [second]}
    bound.request.app.state.worktree_discovery_cache = cache
    bound.request.app.state.resolver.agents["other"] = SimpleNamespace(project="other-project")
    bound.db.register_live_session(
        "extension-only", machine="registered-machine", cwd=None, worktree_id=None,
        repo=None, branch=None, pid=None, role=None, now=time.time(),
    )
    bound.manager._host_index.register(HostRecord("host-only", 12345, 1, 2, extra={"cwd": "/other"}))
    monkeypatch.setattr(bound.manager, "_rec_host_alive", lambda _record: True)
    before = len(bound.manager.list_sessions())
    result = await worktree_native_resume.list_targets(bound.request)
    assert {(item["kind"], item["handle"]) for item in result["targets"]} == {
        ("live", "extension-only"), ("session_host", "host-only"), ("worktree", bound.entry.id),
    }
    workspaces = [item for item in result["targets"] if item["kind"] == "worktree"]
    assert len(workspaces) == 2
    assert {item["project"] for item in workspaces} == {"example-project", "other-project"}
    assert all(item["worktree"]["session_id"] is None for item in workspaces)
    assert len(bound.manager.list_sessions()) == before == 0
    assert not bound.calls
    bound.manager.start_session.assert_not_called()
    bound.manager.resume_session.assert_not_called()


@pytest.mark.asyncio
async def test_same_control_host_and_managed_registration_share_one_representation(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    cache._cache = {"example": [bound.entry]}
    bound.request.app.state.worktree_discovery_cache = cache
    target = replace(
        bound.request.app.state.resolver.resolve("example"), worktree_id=bound.entry.id,
    )
    session = bound.manager.import_native_session(target, "native-original", agent_name="example")
    session.status = SessionStatus.IDLE
    bound.manager._host_index.register(HostRecord(
        session.session_id, 12345, 1, 2, extra={"cwd": target.cwd},
    ))
    monkeypatch.setattr(bound.manager, "_rec_host_alive", lambda _record: True)
    result = await worktree_native_resume.list_targets(bound.request)
    represented = [item for item in result["targets"] if item["handle"] == session.session_id]
    assert len(represented) == 1
    assert represented[0]["sources"] == ["managed", "session_host"]
    assert any(item["kind"] == "worktree" for item in result["targets"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [None, "owner", "project", "path", "transport"])
async def test_duplicate_handle_linkage_requires_the_complete_workspace_scope(
    metadata_boundary: Any, mismatch: str | None,
) -> None:
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    other = replace(
        bound.entry, agent_name="other", machine="other-machine", path=bound.entry.path + "-other",
    )
    cache._cache = {"example": [bound.entry], "other": [other]}
    bound.request.app.state.worktree_discovery_cache = cache
    resolver = bound.request.app.state.resolver
    resolver.agents["other"] = SimpleNamespace(project="other-project", host="other-host")
    target = replace(resolver.resolve("example"), worktree_id=bound.entry.id)
    if mismatch == "project":
        target = replace(target, project="different-project")
    elif mismatch == "path":
        target = replace(target, cwd=bound.entry.path + "-different")
    elif mismatch == "transport":
        target = replace(target, type="ssh", host="different-host")
    agent = "foreign-owner" if mismatch == "owner" else "example"
    session = Session("managed-linkage", "existing controller", target, agent_name=agent)
    session.acp_session_id = "native-original"
    session.status = SessionStatus.IDLE
    bound.db.create_session(
        session_id=session.session_id, name=session.name, agent_name=agent, caller_id=None,
        target_dir=target.cwd, target_type=target.type, status=session.status.value,
        now=time.time(), target_json=target.to_json(), acp_session_id=session.acp_session_id,
    )
    bound.manager._sessions[session.session_id] = session
    result = await worktree_native_resume.list_targets(bound.request)
    rows = {item["owner"]: item["worktree"] for item in result["targets"] if item["kind"] == "worktree"}
    assert rows["other"]["session_id"] is None
    assert rows["other"]["acp_session_id"] is None and rows["other"]["session_live"] is False
    assert rows["example"]["session_id"] == (session.session_id if mismatch is None else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("predecessor_status", [SessionStatus.STOPPED, SessionStatus.IDLE])
async def test_real_handoff_projection_prefers_live_successor_and_honors_exclusion(
    metadata_boundary: Any, predecessor_status: SessionStatus,
) -> None:
    from agent_bridge.client import BridgeClientError
    from agent_bridge.routes.sessions import _session_info
    from agent_bridge.session_start_cli import _resolve_read_worktree_session
    from agent_bridge.session_targeting_cli import _resolve_target

    bound = metadata_boundary
    target = replace(bound.request.app.state.resolver.resolve("example"), worktree_id=bound.entry.id)
    now = time.time()
    for sid, status, age, selected in [
        ("predecessor", predecessor_status, 1, target),
        ("successor", SessionStatus.IDLE, 0, target),
        ("foreign", SessionStatus.IDLE, 2, replace(target, type="ssh", host="foreign-host")),
    ]:
        session = Session(sid, sid, selected, agent_name="example")
        session.status, session.acp_session_id, session.updated_at = status, "native-" + sid, now + age
        bound.db.create_session(
            session_id=sid, name=sid, agent_name="example", caller_id=None,
            target_dir=selected.cwd, target_type=selected.type, status=status.value,
            now=now + age, target_json=selected.to_json(), acp_session_id=session.acp_session_id,
        )
        bound.manager._sessions[sid] = session
    inventory = await worktree_native_resume.list_targets(bound.request)
    workspace = next(item for item in inventory["targets"] if item["kind"] == "worktree")
    if predecessor_status == SessionStatus.STOPPED:
        assert workspace["worktree"]["session_id"] == "successor"

    def get_session(sid: str) -> dict[str, Any]:
        existing = bound.manager.get_session(sid)
        if existing is None:
            raise BridgeClientError(404, "missing")
        return _session_info(existing, bound.manager).model_dump(mode="json")

    def no_head_probe(_target: str) -> Any:
        raise AssertionError("a qualified successor must not require metadata/head hydration")

    client = SimpleNamespace(
        list_targets=lambda: inventory, get_session=get_session,
        list_sessions=lambda: [get_session(session.session_id) for session in bound.manager.list_sessions()],
        hydrate_worktree=no_head_probe,
    )
    assert _resolve_read_worktree_session(
        client, bound.entry.id, exclude_session_id="predecessor",
    ) == "successor"
    if predecessor_status == SessionStatus.STOPPED:
        assert _resolve_target(client, bound.entry.id) == "successor"
    assert not bound.calls
    bound.manager.start_session.assert_not_called()
    bound.manager.resume_session.assert_not_called()


@pytest.mark.asyncio
async def test_failed_inventory_is_visible_without_losing_other_sources(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    cache._cache = {"example": [bound.entry]}
    bound.request.app.state.worktree_discovery_cache = cache
    monkeypatch.setattr(cache._refresh, "metadata", lambda: {
        "state": "stale", "error": "owner_unavailable",
    })
    monkeypatch.setattr(bound.manager._host_index, "locked_inventory", lambda: (_ for _ in ()).throw(
        ValueError("controlled incomplete host inventory"),
    ))
    result = await worktree_native_resume.list_targets(bound.request)
    assert result["sources"]["session_host"]["availability"] == "unavailable"
    assert result["sources"]["worktrees"]["error"] == "owner_unavailable"
    assert len(result["targets"]) == 1 and result["targets"][0]["kind"] == "worktree"
    assert not bound.manager.list_sessions()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [True, False])
async def test_launch_produced_host_record_without_cwd_is_counted_once(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch, managed: bool,
) -> None:
    from agent_bridge.session_host import registered_inventory

    bound = metadata_boundary
    if managed:
        target = replace(bound.request.app.state.resolver.resolve("example"), worktree_id=bound.entry.id)
        session = bound.manager.import_native_session(target, "native-original", agent_name="example")
        session.status = SessionStatus.IDLE
        sid = session.session_id
    else:
        sid = "indexed-host"
    monkeypatch.setattr("zdd.diagnostics.process_start_time", lambda pid: f"birth-{pid}")
    spawned = SimpleNamespace(
        local_port=9000, host_pid=123, child_pid=124, protocol_version=1,
        state_file=bound.entry.path + "-host.json", nonce="a" * 64, boundary="local",
    )
    record = bound.manager._register_host_launch(spawned, sid)
    assert "cwd" not in record.extra
    monkeypatch.setattr(bound.manager, "_rec_host_alive", lambda record: True)
    monkeypatch.setattr(registered_inventory, "registered_hosts", lambda: ([{
        "kind": "session_host", "handle": sid, "sources": ["daemon-instance"],
        "registration": {
            "session_id": sid, "host_pid": 123, "host_process_start_time": "birth-123",
            "cwd": bound.entry.path, "boundary": "local",
        },
    }], {"availability": "available"}))
    result = await worktree_native_resume.list_targets(bound.request)
    hosts = [item for item in result["targets"] if item["kind"] != "worktree"]
    assert len(hosts) == 1
    assert hosts[0]["kind"] == ("managed" if managed else "session_host")
    assert "session_host" in hosts[0]["sources"] and "daemon-instance" in hosts[0]["sources"]


@pytest.mark.asyncio
async def test_blocked_standalone_read_preserves_health_and_coalesces_cancelled_observers(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI
    import httpx

    from agent_bridge.routes import health
    from agent_bridge.session_host import registered_inventory

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    reads: list[None] = []
    host = {
        "kind": "session_host", "handle": "standalone-native", "sources": ["daemon-instance"],
        "registration": {
            "session_id": "standalone-native", "host_pid": 123,
            "host_process_start_time": "birth-123", "boundary": "local",
            "cwd": "/standalone", "liveness": "observed",
        },
    }

    def blocked() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        reads.append(None)
        entered.set()
        try:
            if not release.wait(10):
                return [], {"availability": "unavailable", "reason": "fixture_deadline"}
            return [host], {"availability": "available"}
        finally:
            finished.set()

    monkeypatch.setattr(registered_inventory, "_READ_WAIT_SECONDS", 20.0)
    monkeypatch.setattr(health, "observe_worktree_writer", lambda: {})
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    cache._cache = {"example": [bound.entry]}
    app = FastAPI()
    app.state.session_manager = bound.manager
    app.state.resolver = bound.request.app.state.resolver
    app.state.worktree_discovery_cache = cache
    app.include_router(worktree_native_resume.router)
    app.include_router(health.router)
    bound.db.register_live_session(
        "extension-only", machine="fixture-machine", cwd=None, worktree_id=None,
        repo="example-project", branch=None, pid=None, role=None, now=time.time(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture",
    ) as api:
        monkeypatch.setattr(
            registered_inventory, "registered_hosts", lambda: ([], {"availability": "available"}),
        )
        assert (await api.get("/api/v1/targets")).status_code == 200
        assert (await api.get("/health")).status_code == 200
        monkeypatch.setattr(registered_inventory, "registered_hosts", blocked)
        original = asyncio.create_task(api.get("/api/v1/targets"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert (await api.get("/health")).status_code == 200
            assert not finished.is_set(), "the registry read blocked HTTP handling"
            original.cancel()
            with pytest.raises(asyncio.CancelledError):
                await original
            monkeypatch.setattr(registered_inventory, "_READ_WAIT_SECONDS", .02)
            responses = await asyncio.gather(
                api.get("/api/v1/targets"), api.get("/api/v1/targets"),
            )
            for response in responses:
                report = response.json()
                assert report["sources"]["standalone_session_host"] == {
                    "availability": "unavailable", "reason": "host_observation_pending",
                }
                assert any(item["handle"] == "extension-only" for item in report["targets"])
            assert len(reads) == 1
            release.set()
            assert await asyncio.to_thread(finished.wait, 5)
            recovered = (await api.get("/api/v1/targets")).json()
            assert recovered["sources"]["standalone_session_host"]["availability"] == "available"
            assert any(item["handle"] == "standalone-native" for item in recovered["targets"])
            assert not bound.calls
            bound.manager.start_session.assert_not_called()
            bound.manager.resume_session.assert_not_called()
        finally:
            release.set()
            if not original.done():
                original.cancel()
            await asyncio.gather(original, return_exceptions=True)
            assert await asyncio.to_thread(finished.wait, 5)


@pytest.mark.asyncio
async def test_standalone_observation_error_preserves_other_inventory_sources(
    metadata_boundary: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host import registered_inventory

    def unavailable() -> Any:
        raise OSError("controlled registry read failure")

    monkeypatch.setattr(registered_inventory, "registered_hosts", unavailable)
    bound = metadata_boundary
    cache = worktrees.WorktreeDiscoveryCache()
    cache._cache = {"example": [bound.entry]}
    bound.request.app.state.worktree_discovery_cache = cache
    report = await worktree_native_resume.list_targets(bound.request)
    assert report["sources"]["standalone_session_host"] == {
        "availability": "unavailable", "reason": "OSError",
    }
    assert any(item["kind"] == "worktree" for item in report["targets"])
    assert not bound.calls
