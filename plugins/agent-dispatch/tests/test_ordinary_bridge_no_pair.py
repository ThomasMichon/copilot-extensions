"""Regressions for passing ``no_pair`` through Agent Dispatch ordinary headless startup."""

from __future__ import annotations

import json
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch import bridge, ordinary_bridge
from agent_dispatch.queue import TaskQueue
from agent_dispatch.queue_common import Task
from tests._hosting_owner import admission_owner as admission_owner

pytestmark = pytest.mark.contract("agent_dispatch.ordinary_bridge")


def _make_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_create: bool = False,
) -> tuple[dict[str, Any], Any, list[tuple[str, list[str]]]]:
    queue = TaskQueue(tmp_path / "tasks.db")
    task = queue.create(title="Headless no-pair task", repo="example")
    assert isinstance(task, Task)
    reservation, _ = queue.reserve_spawn(task.id, reserved_by="supervisor", driver="ordinary-bridge")
    snapshot: dict[str, Any] = {**asdict(task), "spawn_reservation_key": reservation.key}
    calls: list[tuple[str, list[str]]] = []

    class Client:
        def get(self, task_id: str) -> dict[str, Any]:
            row = queue.get(task_id)
            assert row is not None
            return asdict(row)

        def get_reservation(self, key: str) -> dict[str, Any]:
            row = queue.get_reservation(key)
            assert row is not None
            return asdict(row)

        def record_spawn_allocation(self, key: str, project: str) -> dict[str, Any]:
            return asdict(queue.record_spawn_allocation(key, project))

        def record_created_agent(self, key: str, **facts: Any) -> dict[str, Any]:
            calls.append(("store", []))
            return asdict(ordinary_bridge.record_created_agent(queue, key, **facts))

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert argv[1] == "--json"
        command = argv[2]
        calls.append((command, list(argv)))
        if command == "create":
            if fail_create:
                return subprocess.CompletedProcess(
                    argv, 1, "", "daemon speaks HTTP protocol v52; requires v53",
                )
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "session_id": "bridge-np",
                "ready": True,
                "status": "awaiting_first_prompt",
                "creation": {
                    "status": "complete",
                    "replayed": False,
                    "worktree": {
                        "id": "worktree-np",
                        "creation_nonce": "nonce-np",
                        "execution_machine": "host-a",
                    },
                },
                "connection": {
                    "worktree_id": "worktree-np",
                    "repo": "example",
                    "native_session_id": "native-np",
                    "target_dir": "synthetic-worktree-np",
                },
            }), "")
        if command == "send":
            invocation = json.loads(str(kwargs["input"]))
            return subprocess.CompletedProcess(argv, 0, json.dumps({
                "version": 1,
                "outcome": "delivered",
                "admission": "accepted",
                "queued": False,
                "invocation_key": invocation["invocation_key"],
                "session_id": "bridge-np",
                "native_session_id": "native-np",
                "turn_index": 0,
            }), "")
        raise AssertionError(f"unexpected bridge command: {argv}")

    monkeypatch.setattr(bridge, "registered_agent_project", lambda _agent, strict=False: "example")
    monkeypatch.setattr(ordinary_bridge, "agent_bridge_launch_prefix", lambda: ["agent-bridge"])
    monkeypatch.setattr(ordinary_bridge.subprocess, "run", run)
    return snapshot, Client(), calls


def test_ordinary_bridge_local_headless_carries_no_pair_and_protocol_v53(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission_owner: Any,
) -> None:
    assert ordinary_bridge.KEYED_WORKSPACE_NO_PAIR_PROTOCOL == 53
    task, client, calls = _make_startup(tmp_path, monkeypatch)

    result = ordinary_bridge.start(
        task, client=client, agent="local", project="example",
        prompt="Start headless work", charter="reviewer", no_pair=True,
    )
    assert result["session"] == "local-body:bridge-np"
    create_argv = next(argv for kind, argv in calls if kind == "create")
    assert "--no-pair" in create_argv
    assert create_argv[create_argv.index("--min-daemon-protocol") + 1] == "53"
    assert "--worktree-id" not in create_argv


def test_ordinary_bridge_local_headless_omits_no_pair_when_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission_owner: Any,
) -> None:
    task, client, calls = _make_startup(tmp_path, monkeypatch)

    result = ordinary_bridge.start(
        task, client=client, agent="local", project="example",
        prompt="Start paired work", charter="reviewer", no_pair=False,
    )
    assert result["session"] == "local-body:bridge-np"
    create_argv = next(argv for kind, argv in calls if kind == "create")
    assert "--no-pair" not in create_argv
    assert (
        create_argv[create_argv.index("--min-daemon-protocol") + 1]
        == str(ordinary_bridge.KEYED_NATIVE_PROTOCOL)
    )


def test_ordinary_bridge_local_no_pair_fails_closed_on_older_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admission_owner: Any,
) -> None:
    task, client, calls = _make_startup(tmp_path, monkeypatch, fail_create=True)

    with pytest.raises(ordinary_bridge.CreatedAgentUnrecorded, match="v53"):
        ordinary_bridge.start(
            task, client=client, agent="local", project="example",
            prompt="Start headless work", charter="reviewer", no_pair=True,
        )
    assert not any(kind == "store" for kind, _ in calls)
    create_argv = next(argv for kind, argv in calls if kind == "create")
    assert "--no-pair" in create_argv
    assert create_argv[create_argv.index("--min-daemon-protocol") + 1] == "53"
