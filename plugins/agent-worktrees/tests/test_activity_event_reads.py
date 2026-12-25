"""Activity-log retention and the per-worktree event reads of resident sweeps."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from agent_worktrees import activity, jsonl_cache


@pytest.fixture(autouse=True)
def _install_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "agent_worktrees.config.install_dir", lambda: tmp_path / ".agent-worktrees",
    )
    jsonl_cache.clear()


def _write_log(lines: list[str]) -> Path:
    log = activity.log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(line + "\n" for line in lines))
    return log


def test_prune_applies_shorter_boot_trace_retention() -> None:
    now = datetime.now(timezone.utc)
    old, fresh = (now - timedelta(days=2)).isoformat(), now.isoformat()
    log = _write_log([
        f'{{"ts": "{old}", "event": "boot_trace", "phase": "old"}}',
        f'{{"ts": "{fresh}", "event": "boot_trace", "phase": "new"}}',
        f'{{"ts": "{old}", "event": "worktree_created", "worktree_id": "wt"}}',
    ])
    assert activity._prune(log, retention_days=7) == 2
    assert [(r["event"], r.get("phase")) for r in activity.read_events()] == [
        ("boot_trace", "new"), ("worktree_created", None),
    ]


def test_prune_gives_non_string_events_the_default_retention() -> None:
    now = datetime.now(timezone.utc)
    old, recent = (now - timedelta(days=30)).isoformat(), (now - timedelta(days=2)).isoformat()
    log = _write_log([
        f'{{"ts": "{old}", "event": ["boot_trace"], "n": 1}}',
        f'{{"ts": "{recent}", "event": {{"name": "boot_trace"}}, "n": 2}}',
        f'{{"ts": "{recent}", "event": "worktree_created", "n": 3}}',
    ])
    assert activity._prune(log, retention_days=7) == 2
    assert [r["n"] for r in activity.read_events()] == [2, 3]


def test_per_worktree_reads_of_a_large_log_resume_from_one_event_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resident monitor queries two events for every tracked worktree on
    each sweep. Against a log too large to retain, those reads must reuse one
    incremental cursor per event rather than rescanning per worktree, even
    when the worktrees outnumber the reader's query cache."""
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", 0)
    monkeypatch.setattr(jsonl_cache, "_MAX_QUERIES", 4)
    for index in range(10):
        activity.log_event(
            "handoff_cutover_spawn", worktree_id=f"wt-{index}", handoff_token=f"t{index}",
        )
    jsonl_cache.clear()
    scans: list[tuple[int, tuple[str, ...]]] = []
    real_scan = jsonl_cache._scan

    def _spy(handle: BinaryIO, offset: int, size: int, *args: Any) -> Any:
        scans.append((offset, args[1]))
        return real_scan(handle, offset, size, *args)

    monkeypatch.setattr(jsonl_cache, "_scan", _spy)
    for _sweep in range(2):
        for index in range(10):
            got = activity.read_events(worktree_id=f"wt-{index}", event="handoff_cutover_spawn")
            assert [r["handoff_token"] for r in got] == [f"t{index}"]
    assert scans == [(0, ("event",))]

    size = activity.log_path().stat().st_size
    activity.log_event("handoff_cutover_spawn", worktree_id="wt-3", handoff_token="again")
    got = activity.read_events(worktree_id="wt-3", event="handoff_cutover_spawn")
    assert [r["handoff_token"] for r in got] == ["t3", "again"]
    assert scans[1:] == [(size, ("event",))]


@pytest.mark.parametrize("retained_bytes", [1 << 30, 0], ids=["retained", "unretained"])
def test_unchanged_per_worktree_sweep_traverses_only_each_worktree_s_records(
    monkeypatch: pytest.MonkeyPatch, retained_bytes: int,
) -> None:
    """A sweep over W worktrees reads each worktree's own records from an
    index, not the event's whole history W times."""
    monkeypatch.setattr(jsonl_cache, "_MAX_RETAINED_BYTES", retained_bytes)
    for index in range(40):
        activity.log_event("handoff_predecessor_retire", worktree_id=f"wt-{index % 10}")
    jsonl_cache.clear()
    returned: list[int] = []
    keyed: list[int] = []
    real_parse, real_key = activity._parse_all_events, jsonl_cache._index_key

    def _parse(*args: Any, **kwargs: Any) -> Any:
        records = real_parse(*args, **kwargs)
        returned.append(len(records))
        return records

    def _key(*args: Any) -> Any:
        keyed.append(1)
        return real_key(*args)

    monkeypatch.setattr(activity, "_parse_all_events", _parse)
    monkeypatch.setattr(jsonl_cache, "_index_key", _key)
    for sweep in range(2):
        returned.clear()
        keyed.clear()
        for index in range(10):
            got = activity.read_events(worktree_id=f"wt-{index}", event="handoff_predecessor_retire")
            assert {r["worktree_id"] for r in got} == {f"wt-{index}"} and len(got) == 4
        assert returned == [4] * 10
        if sweep:
            assert keyed == []
