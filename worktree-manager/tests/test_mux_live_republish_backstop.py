"""Live-mapping backstop cadence against the consumer's staleness window."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from worktree_manager import mux_daemon_live
from worktree_manager import mux_mapping_registry

# agent-worktrees treats a live mapping as stale once its last receipt is
# older than this (``mux_link.MAPPING_STALE_AFTER_SECONDS``).
_CONSUMER_STALE_AFTER_S = 45.0


def _entry(name: str) -> dict[str, Any]:
    return {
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
