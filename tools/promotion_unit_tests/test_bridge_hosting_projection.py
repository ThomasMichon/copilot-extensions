"""Represented events do not establish native hosting or process activity."""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
BRIDGE = "plugins/agent-bridge/src/agent_bridge/"


def load(monkeypatch: pytest.MonkeyPatch, name: str, relative: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def package(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    module = ModuleType(name)
    module.__path__ = []
    monkeypatch.setitem(sys.modules, name, module)


@pytest.mark.parametrize("scenario", [
    "stopped", "ended", "bare-native", "cached-hint", "current-cli", "conflicting-live-id",
])
def test_retained_native_hosting_uses_current_execution_evidence(
    monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    root = "_retained_hosting_inventory"
    package(monkeypatch, root)
    for name in ("bridge_native_activity", "bridge_observations"):
        load(monkeypatch, root + "." + name, BRIDGE + name + ".py")
    helper = load(monkeypatch, root + ".bridge_inventory", BRIDGE + "bridge_inventory.py")
    warm_mux = scenario in ("bare-native", "cached-hint", "conflicting-live-id")
    workspace: dict[str, Any] = {
        "kind": "worktree", "handle": "workspace", "project": "example",
        "observation": {
            "completeness": "complete" if warm_mux else "incomplete",
            "freshness": "fresh" if warm_mux else "stale",
        },
        "worktree": {
            "id": "workspace", "path": "/work/example", "machine": "fixture",
            "last_session_id": "native", "session_count": 1,
            "mux_session": warm_mux,
            "session_bound_live": scenario == "cached-hint",
            "session_lock_live": scenario == "bare-native",
        },
    }
    managed: dict[str, Any] = {
        "kind": "managed", "handle": "managed",
        "session": {
            "session_id": "managed", "acp_session_id": "native",
            "project": "example", "worktree_id": "workspace",
            "target_dir": "/work/example", "target_type": "local",
            "status": "ended" if scenario == "ended" else "stopped", "mode": "acp",
        },
    }
    represented: dict[str, Any] = {
        "kind": "live", "handle": "native",
        "registration": {"session_id": "native", "cwd": "/work/example", "status": "live"},
    }
    targets = [workspace, managed, represented]
    if scenario == "current-cli":
        targets.append({
            **managed, "handle": "current-managed",
            "session": {
                **managed["session"], "session_id": "current-managed",
                "status": "running", "read_only": True, "mode": "cli",
            },
        })
    if scenario == "conflicting-live-id":
        targets.append({
            **represented, "handle": "different-native",
            "registration": {
                **represented["registration"], "session_id": "different-native",
                "worktree_id": "workspace",
            },
        })
    report = helper.project_bridges(
        targets,
        {"worktrees": {"completeness": "incomplete", "freshness": "stale"}},
        project="example",
    )
    if scenario == "conflicting-live-id":
        with pytest.raises(helper.BridgeSelectionError) as refused:
            helper.select_bridge(report, "workspace")
        assert refused.value.status == 409
        assert report["bridges"][0]["session_id"] is None
        return
    for selector in ("workspace", "native", "managed"):
        row = helper.select_bridge(report, selector)["bridge"]
        assert row["session_id"] == row["registered_session_id"] == "native"
        assert row["retained_managed_session_id"] == "managed"
        assert row["hosting"] == ("cli" if scenario == "current-cli" else "acp")
        assert row["transport"] == "local"
    assert report["complete"] is False


@pytest.mark.parametrize("copilot_live", [False, True])
def test_native_activity_uses_current_workspace_process_binding(
    monkeypatch: pytest.MonkeyPatch, copilot_live: bool,
) -> None:
    root = "_native_activity_inventory"
    package(monkeypatch, root)
    for name in ("bridge_native_activity", "bridge_observations"):
        load(monkeypatch, root + "." + name, BRIDGE + name + ".py")
    helper = load(monkeypatch, root + ".bridge_inventory", BRIDGE + "bridge_inventory.py")
    workspace = {
        "kind": "worktree", "handle": "workspace", "project": "example",
        "worktree": {
            "id": "workspace", "path": "/work/example", "machine": "fixture",
            "last_session_id": "previous-native", "session_count": 1,
            "session_bound_live": True,
            "session_lock_live": copilot_live,
            "live_session_ids": ["current-native"] if copilot_live else [],
        },
    }
    extension = {
        "kind": "live", "handle": "previous-native",
        "registration": {
            "session_id": "previous-native", "worktree_id": "workspace",
            "repo": "example", "machine": "fixture", "cwd": "/work/example",
            "status": "live",
        },
    }
    (row,) = helper.project_bridges(
        [workspace, extension],
        {"worktrees": {"completeness": "complete", "freshness": "fresh"}},
        project="example",
    )["bridges"]
    assert row["live"] is copilot_live
    assert row["session_id"] == ("current-native" if copilot_live else "previous-native")
    if copilot_live:
        assert row["registered_session_id"] is None


@pytest.mark.parametrize("host", [None, "fixture"])
@pytest.mark.parametrize("hosting", ["acp", "mux"])
def test_retained_hosting_keeps_current_registered_admission(
    monkeypatch: pytest.MonkeyPatch, host: str | None, hosting: str,
) -> None:
    root = "_retained_hosting_send"
    package(monkeypatch, root)
    adapter = load(monkeypatch, root + ".bridge_send_cli", BRIDGE + "bridge_send_cli.py")
    load(monkeypatch, root + ".send_outcome", BRIDGE + "send_outcome.py")
    effects: list[str] = []
    row = {
        "status": "running", "session_id": "native", "hosting": hosting,
        "managed_session_id": None, "registered_session_id": "native",
        "retained_managed_session_id": "managed", "route": {"host": "fixture"},
    }
    client = SimpleNamespace(resolve_bridge=lambda *_args, **_kwargs: {"bridge": row})
    for name, value in {
        "__main__": SimpleNamespace(_get_client=lambda **_kwargs: client),
        "client": SimpleNamespace(BridgeClientError=RuntimeError, BridgeConnectionError=ConnectionError),
        "bridge_listing_cli": SimpleNamespace(_scope=lambda _args: {"project": "example"}),
        "client_protocol_floor": SimpleNamespace(hold_protocol_floor=lambda *_args: None),
        "hosting_admission_cli": SimpleNamespace(configure_client=lambda *_args: None),
        "session_targeting_cli": SimpleNamespace(
            _resolve_prompt=lambda *_args, **_kwargs: "original work",
            _submit_and_stream=lambda *_args, **_kwargs: pytest.fail("must not change owner"),
            _deliver_to_live_session=lambda *_args: effects.append("registered"),
        ),
        "bridge_remote_send_cli": SimpleNamespace(send=lambda *_args: effects.append("remote")),
    }.items():
        monkeypatch.setitem(sys.modules, root + "." + name, value)
    args = argparse.Namespace(target="workspace", bridge=True, idempotency_key="original", host=host)
    adapter.send(args)
    assert effects == ["remote" if host else "registered"]
