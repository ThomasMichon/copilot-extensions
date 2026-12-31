"""Verify that convergence distinguishes session MCP script children from daemons."""

from __future__ import annotations

import os
from pathlib import Path

from tools.runtime_smoke_test import detect_version_drift


def test_stale_mcp_script_needs_matching_session_parent(tmp_path: Path) -> None:
    now = 2_000_000.0
    root = tmp_path / ".agent-mcp"
    root.mkdir()
    marker = root / "current-version"
    marker.write_text("current\n", encoding="utf-8")
    os.utime(marker, (now - 1000, now - 1000))
    old = root / "versions" / "old" / "bin" / "python"
    unrelated = root / "versions" / "different" / "bin" / "python"
    command = f'"{old}" -I "{tmp_path / "session-entry.py"}"'
    processes: list[tuple[int, str] | tuple[int, str, int]] = [
        (1, f'"{old}" -B -m agent_mcp bridge --config example.yml', 0),
        (2, command, 1),
        (3, command, 99),
        (4, f'"{old}" -m agent_mcp serve', 0),
        (5, command, 4),
        (6, f'"{unrelated}" -m agent_mcp forward', 0),
        (7, command, 6),
        (8, f'"{old}" -c print(1) -m agent_mcp bridge', 0),
        (9, command, 8),
        (10, command),
    ]
    stale, exempted = detect_version_drift(
        home=tmp_path, processes=processes, grace_seconds=900, now_epoch=now,
    )
    assert 2 in {row["pid"] for row in exempted}
    assert {row["pid"] for row in stale} & {2, 3, 4, 5, 7, 9, 10} == {3, 4, 5, 7, 9, 10}
