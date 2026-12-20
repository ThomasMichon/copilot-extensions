"""Live-mapping backstop cadence and periodic session verification."""

from __future__ import annotations

import importlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from agent_remote_driver.mux_observation_types import Observation
from work_coalescing_singleton import CoalescingServer

from worktree_manager import mux_daemon
from worktree_manager import mux_daemon_live
from worktree_manager import mux_discovery
from worktree_manager import mux_mapping_registry

ROOT = Path(__file__).resolve().parents[2]
_AGENT_WORKTREES_SRC = ROOT / "plugins" / "agent-worktrees" / "src"

# agent-worktrees treats a live mapping as stale once its last receipt is
# older than this (``mux_link.MAPPING_STALE_AFTER_SECONDS``).
_CONSUMER_STALE_AFTER_S = 45.0


def _entry(name: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "project": "proj",
        "worktree_id": name,
        "worktree_path": f"D:\\Src\\proj.worktrees\\{name}",
        "mux_session": name,
        "mux_bin": "fixture-mux",
        "session_incarnation": "sess:1",
        "panes": [{"pane_id": "%1", "role": "head", "live": True}],
        "attached_clients": 1,
        "live": True,
        "mapping_revision": 1,
        "observed_at": "2026-09-25T00:00:00Z",
    }
    base.update(overrides)
    return base


def test_default_backstop_keeps_a_slow_partially_failed_pass_inside_stale_window(tmp_path: Path) -> None:
    """A failed sequential pass aborts at the failing mapping and the next
    1 s tick restarts it from the first mapping, timed from the last
    successful pass's start. With five live mappings whose request and
    release each take 1.9 s (just under the 2 s deadline) and one failure
    on the fifth, every receipt gap must stay inside the staleness window."""
    call_s = 1.9
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    names = [f"wt-{index}" for index in range(5)]
    for name in names:
        assert registry.register(_entry(name))["applied"]
    clock = 0.0
    passes = 0
    receipts: dict[str, list[float]] = {name: [] for name in names}

    def publish(entry: dict[str, Any], *, ensure_monitor: bool) -> dict[str, Any]:
        nonlocal clock
        clock += call_s
        name = str(entry["worktree_id"])
        applied = not (passes == 1 and name == names[-1])
        if applied:
            receipts[name].append(clock)
        clock += call_s
        return {"applied": applied}

    last_at: float | None = None
    published: str | None = None
    while clock < 240.0:
        now = clock
        if mux_mapping_registry.live_mapping_republish_due("gen-1", published, last_at, now):
            if mux_daemon_live.republish_live_mappings(registry, ensure_monitor=False, publish=publish):
                last_at, published = now, "gen-1"
            passes += 1
        clock += 1.0

    assert passes >= 3
    for name in names:
        gaps = [later - earlier for earlier, later in zip(receipts[name], receipts[name][1:])]
        assert gaps and max(gaps) < _CONSUMER_STALE_AFTER_S, (name, gaps)


def test_republish_retires_confirmed_absent_tmux_sessions_with_one_batch_call_per_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-alive", mux_bin="tmux", session_incarnation="$1:100"))["applied"]
    assert registry.register(_entry("wt-dead", mux_bin="tmux", session_incarnation="$2:200"))["applied"]
    assert registry.register(
        _entry("wt-empty-server", mux_bin="/usr/bin/tmux", session_incarnation="$3:300")
    )["applied"]

    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        assert argv[1] == "list-sessions"
        if argv[0] == "tmux":
            return subprocess.CompletedProcess(argv, 0, stdout="wt-alive\t$1:100\n", stderr="")
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="no server running on /tmp/tmux-1000/default\n",
        )

    monkeypatch.setattr(mux_discovery, "run_mux_child", fake_run)
    published: list[tuple[str, bool]] = []

    def publish(entry: dict[str, Any], *, ensure_monitor: bool) -> dict[str, Any]:
        published.append((entry["worktree_id"], bool(entry["live"])))
        return {"applied": True}

    assert mux_daemon_live.republish_live_mappings(registry, ensure_monitor=False, publish=publish)
    assert [argv[0] for argv in calls] == ["tmux", "/usr/bin/tmux"]
    assert registry.get("proj", "wt-alive")["live"] is True
    assert registry.get("proj", "wt-dead")["live"] is False
    assert registry.get("proj", "wt-empty-server")["live"] is False
    assert ("wt-dead", False) in published
    assert ("wt-empty-server", False) in published
    assert ("wt-alive", True) in published
    assert ("wt-dead", True) not in published
    assert ("wt-empty-server", True) not in published

    # Subsequent backstop pass only checks and republishes the surviving live session.
    calls.clear()
    published.clear()
    assert mux_daemon_live.republish_live_mappings(registry, ensure_monitor=False, publish=publish)
    assert [argv[0] for argv in calls] == ["tmux"]
    assert published == [("wt-alive", True)]


def test_republish_retires_stale_native_incarnation_but_preserves_legacy_incarnation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-replaced", mux_bin="tmux", session_incarnation="$1:100"))["applied"]
    assert registry.register(_entry("wt-legacy", mux_bin="tmux", session_incarnation="sess:1"))["applied"]

    monkeypatch.setattr(
        mux_discovery, "run_mux_child",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0, stdout="wt-replaced\t$9:900\nwt-legacy\t$5:500\n", stderr="",
        ),
    )
    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False,
        publish=lambda entry, **kw: published.append((entry["worktree_id"], bool(entry["live"]))) or {"applied": True},
    )
    assert registry.get("proj", "wt-replaced")["live"] is False
    assert registry.get("proj", "wt-legacy")["live"] is True
    assert published == [("wt-replaced", False), ("wt-legacy", True)]


def test_republish_psmux_uses_native_list_psmux_once_without_cli_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-live", mux_bin="psmux", session_incarnation="$1:100"))["applied"]
    assert registry.register(
        _entry("wt-gone", mux_bin="C:\\tools\\psmux.exe", session_incarnation="$2:200")
    )["applied"]

    monkeypatch.setattr(mux_discovery, "run_mux_child", lambda *a, **k: pytest.fail("passive psmux CLI"))
    list_calls: list[float] = []

    def fake_list_psmux(*, timeout: float = 5.0) -> dict[str, Observation]:
        list_calls.append(timeout)
        return {"wt-live": Observation("present", clients=1, incarnation="$1:100")}

    monkeypatch.setattr(mux_discovery, "list_psmux", fake_list_psmux)
    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False,
        publish=lambda entry, **kw: published.append((entry["worktree_id"], bool(entry["live"]))) or {"applied": True},
    )
    assert len(list_calls) == 1
    assert registry.get("proj", "wt-live")["live"] is True
    assert registry.get("proj", "wt-gone")["live"] is False
    assert published == [("wt-gone", False), ("wt-live", True)]


@pytest.mark.parametrize("mux_bin,outcome", [
    ("tmux", subprocess.TimeoutExpired(["tmux", "list-sessions"], 2.0)),
    ("tmux", OSError("boom")),
    ("tmux", subprocess.CompletedProcess(["tmux", "list-sessions"], 1, stdout="", stderr="Permission denied\n")),
    ("tmux", subprocess.CompletedProcess(["tmux", "list-sessions"], 0, stdout="", stderr="warning\n")),
    ("tmux", subprocess.CompletedProcess(["tmux", "list-sessions"], 0, stdout="wt-1\tnot-native\n", stderr="")),
    ("psmux.exe", None),
    ("psmux.exe", {"wt-1": Observation("unknown", "timeout")}),
])
def test_republish_fails_closed_on_enumeration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mux_bin: str, outcome: Any,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-1", mux_bin=mux_bin, session_incarnation="$1:100"))["applied"]
    before = registry.snapshot()

    if mux_bin == "psmux.exe":
        monkeypatch.setattr(mux_discovery, "run_mux_child", lambda *a, **k: pytest.fail("passive psmux CLI"))
        monkeypatch.setattr(mux_discovery, "list_psmux", lambda **kw: outcome)
    elif isinstance(outcome, BaseException):
        def raise_exc(*a: Any, **k: Any) -> Any:
            raise outcome

        monkeypatch.setattr(mux_discovery, "run_mux_child", raise_exc)
    else:
        monkeypatch.setattr(mux_discovery, "run_mux_child", lambda *a, **k: outcome)

    published: list[tuple[str, bool]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False,
        publish=lambda entry, **kw: published.append((entry["worktree_id"], bool(entry["live"]))) or {"applied": True},
    )
    assert registry.snapshot() == before
    assert published == [("wt-1", True)]


def test_republish_retirement_does_not_clobber_concurrent_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(_entry("wt-1", mux_bin="tmux", session_incarnation="$1:100", mapping_revision=1))["applied"]

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        # Concurrent launcher replaces wt-1 before list-sessions returns its stale empty view.
        assert registry.register(
            _entry("wt-1", mux_bin="tmux", session_incarnation="$2:200", mapping_revision=2)
        )["applied"]
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="no server running on /tmp/tmux-1000/default\n",
        )

    monkeypatch.setattr(mux_discovery, "run_mux_child", fake_run)
    published: list[dict[str, Any]] = []
    assert mux_daemon_live.republish_live_mappings(
        registry, ensure_monitor=False,
        publish=lambda entry, **kw: published.append(dict(entry)) or {"applied": True},
    )
    stored = registry.get("proj", "wt-1")
    assert stored is not None
    assert stored["live"] is True
    assert stored["session_incarnation"] == "$2:200"
    assert stored["mapping_revision"] == 2
    assert published == []


def test_republish_tombstone_clears_real_managed_mux_cache_and_unblocks_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real consumer proof across mux-live-v1 -> ManagedMuxCache -> status-monitor union -> reclaim."""
    monkeypatch.syspath_prepend(str(_AGENT_WORKTREES_SRC))
    mux_link = importlib.import_module("agent_worktrees.mux_link")
    status_monitor_runtime = importlib.import_module("agent_worktrees.status_monitor_runtime")
    reclaim_cli = importlib.import_module("agent_worktrees.reclaim_cli")
    worktrees_client = importlib.import_module("agent_worktrees.worktrees_client")

    cache = mux_link.ManagedMuxCache(tmp_path / "mux-cache.json")
    server = CoalescingServer(mux_link.build_compute(cache), linger_seconds=5.0, subscriber_ttl=30.0)
    server.start()
    lock = tmp_path / "status-monitor.lock"
    rv = server.rendezvous()
    lock.write_text(json.dumps({
        "managed_mux_endpoint": rv["endpoint"],
        "managed_mux_token": rv["token"],
        "managed_mux_generation": rv["generation"],
    }), encoding="utf-8")

    registry = mux_mapping_registry.MuxMappingRegistry(tmp_path / "mux-mapping.json")
    assert registry.register(
        _entry("wt-dead", mux_session="wt-dead", mux_bin="tmux", session_incarnation="$1:100")
    )["applied"]

    live_stdout = ["wt-dead\t$1:100\n"]
    live_rc = [0]
    live_stderr = [""]

    monkeypatch.setattr(
        mux_discovery, "run_mux_child",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, live_rc[0], stdout=live_stdout[0], stderr=live_stderr[0],
        ),
    )
    monkeypatch.setattr(reclaim_cli.cfg, "project_name", lambda: "proj")
    monkeypatch.setattr(
        worktrees_client, "read_current",
        lambda request, *, recover: {
            "worktrees": [{
                "id": "wt-dead",
                "mux_session": "wt-dead" in status_monitor_runtime._monitor_managed_session_union(cache, {})[1],
                "fact_provenance": {
                    "session": {"quality": "current"},
                    "mux": {"quality": "current"},
                },
            }],
            "projection": {"quality": "current", "observed_at": 200, "revision": 1},
        },
    )

    try:
        # 1. While session exists, backstop publishes it live and ManagedMuxCache keeps mux_session=True.
        assert mux_daemon._republish_live_mappings(
            registry, ensure_monitor=False, status_monitor_lock=lambda: lock,
        )
        assert cache.live_session_names() == {"wt-dead"}
        assert status_monitor_runtime._monitor_managed_session_union(cache, {})[1] == {"wt-dead"}
        assert not reclaim_cli._confirm_clear_publication("wt-dead", after=100, timeout=0)["confirmed"]

        # 2. Session crashes without calling remove_mapping: mux-mapping.json still says live=True.
        live_rc[0] = 1
        live_stdout[0] = ""
        live_stderr[0] = "no server running on /tmp/tmux-1000/default\n"
        assert registry.get("proj", "wt-dead")["live"] is True

        # 3. Next periodic verification retires the mapping and publishes live=False over mux-live-v1.
        assert mux_daemon._republish_live_mappings(
            registry, ensure_monitor=False, status_monitor_lock=lambda: lock,
        )
        assert registry.get("proj", "wt-dead")["live"] is False
        assert cache.live_session_names() == set()
        assert cache.has_any_live() is False
        assert status_monitor_runtime._monitor_managed_session_union(cache, {})[1] == set()
        assert reclaim_cli._confirm_clear_publication("wt-dead", after=100, timeout=1)["confirmed"] is True
    finally:
        cache.close()
        server.close()
