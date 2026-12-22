from typing import Any

from worktree_manager.production_picker.picker_tui import derive
from worktree_manager.production_picker.prune import DESCRIPTOR_VERSION


def _raw(closure: dict[str, object]) -> dict[str, Any]:
    return {
        "id": "anomalous-potato-win-20260715-0000-abcd",
        "machine": "anomalous-potato",
        "title": "Feeder cam",
        "status": "finalized",
        "state": "completed",
        "closure": closure,
    }


def test_qualified_merged_display_is_not_grouped_as_completed() -> None:
    payload: dict[str, object] = {
        "version": DESCRIPTOR_VERSION,
        "label": "MERGED",
        "style": "merged-blocked",
        "compact": "MERGED C1",
        "closure": {"final": False},
        "claims": {"held": 1},
        "follow_ups": {"open": 0},
        "action": {"disposition": "blocked"},
        "display": {
            "label": "MERGED", "style": "merged-blocked", "compact": "MERGED C1",
            "finalized": False,
            "aggregate": {"label": "DIRTY*", "style": "dirty", "compact": "DIRTY* C1"},
        },
    }
    row = derive.norm(_raw(payload), "anomalous-potato", "win")
    assert row["state"] == "DIRTY*"
    assert row["status_markers"] == "C1"
    assert derive.bucket([row]) == ([], [row], [])
