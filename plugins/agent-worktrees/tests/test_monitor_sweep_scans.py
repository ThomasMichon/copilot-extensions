"""Scans the resident status monitor repeats on every roster publish.

The monitor publishes each project roster inside a TTL-bounded config-cache
scope. These tests cover the claim-kind drop-in scan that scope now shares
across roster rows, and the single-pass session-state listing used by fleet
binding discovery.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import (
    claim_kinds_registry,
    config_cache,
    process_table_cache,
    reclaim,
    remux,
    sessions,
)
from agent_worktrees.reclaim_binding import resolve_bound_copilots


def _write_claim_kind(plugins_root: Path, kind: str, priority: int) -> None:
    claim_kinds_dir = plugins_root / "acme-org" / "p1" / "claim-kinds"
    claim_kinds_dir.mkdir(parents=True, exist_ok=True)
    (claim_kinds_dir / f"{kind}.json").write_text(
        json.dumps({"kind": kind, "priority": priority}), encoding="utf-8",
    )


def test_claim_kind_discovery_shares_one_scan_inside_config_cache_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_claim_kind(tmp_path, "bug", 1)
    scans: list[Path] = []
    original = claim_kinds_registry._scan_claim_kind_contributions

    def counting_scan(root: Path) -> tuple[claim_kinds_registry.ClaimKindContribution, ...]:
        scans.append(root)
        return original(root)

    monkeypatch.setattr(claim_kinds_registry, "_scan_claim_kind_contributions", counting_scan)

    with config_cache.ConfigCacheSession(ttl=None).scope():
        first = claim_kinds_registry.effective_pecking_order(tmp_path)
        first.clear()
        assert claim_kinds_registry.effective_pecking_order(tmp_path)["bug"] == 1
        assert claim_kinds_registry.discover_claim_kind_contributions(tmp_path)[0].kind == "bug"
    assert len(scans) == 1

    claim_kinds_registry.discover_claim_kind_contributions(tmp_path)
    claim_kinds_registry.discover_claim_kind_contributions(tmp_path)
    assert len(scans) == 3


def _make_session(state_dir: Path, sid: str, cwd: str, pids: list[int]) -> Path:
    entry = state_dir / sid
    entry.mkdir()
    (entry / "workspace.yaml").write_text(f"cwd: {cwd}\n", encoding="utf-8")
    for pid in pids:
        (entry / f"inuse.{pid}.lock").write_text("x", encoding="utf-8")
    return entry


def test_fleet_scan_reads_only_lock_names_in_sorted_session_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_session(tmp_path, "s2", "/w/b", [2])
    first = _make_session(tmp_path, "s1", "/w/a", [1])
    (first / "inuse.notapid.lock").write_text("x", encoding="utf-8")
    (first / "inuse.3.lock.tmp").write_text("x", encoding="utf-8")
    (first / "other.4.lock").write_text("x", encoding="utf-8")
    (tmp_path / "loose-file").write_text("x", encoding="utf-8")
    copilots = {1, 2, 3, 4}
    table: dict[int, dict[str, Any]] = {pid: {"ppid": 0, "name": "copilot"} for pid in copilots}
    worktrees = {"/w/a": "a", "/w/b": "b"}

    def no_pane_ttys(mux_bin: str | None = None) -> set[str]:
        return set()

    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(sessions, "_is_process_alive", lambda pid: pid in copilots)
    monkeypatch.setattr(sessions, "_is_copilot_process", lambda pid: pid in copilots)
    monkeypatch.setattr(sessions, "_is_detached_session", lambda entry: False)
    monkeypatch.setattr(reclaim, "_resolve_worktree_id_for_cwd", worktrees.get)
    monkeypatch.setattr(reclaim, "build_process_table", lambda: table)
    monkeypatch.setattr(remux, "tmux_pane_ttys", no_pane_ttys)
    process_table_cache.clear()

    assert reclaim._lock_pids(first) == [1]
    rows = resolve_bound_copilots()
    assert [(row["session_id"], row["pid"]) for row in rows] == [("s1", 1), ("s2", 2)]
