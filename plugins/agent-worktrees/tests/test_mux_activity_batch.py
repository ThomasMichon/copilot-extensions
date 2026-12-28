"""The owner batch reads only qualified transcripts and metadata."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import __main__ as cli, locks, mux_activity_batch as batch, procs, sessions


def test_activity_batch_checks_panes_and_transcript_fingerprints_twice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    identities = [("native-a", "tree-a", 300), ("native-b", "tree-b", 301)]
    for native, _, pid in identities:
        directory = tmp_path / native
        directory.mkdir()
        (directory / f"inuse.{pid}.lock").write_text("")
        (directory / "events.jsonl").write_text(
            '{"type":"session.start","timestamp":1,"data":{}}\n'
            '{"type":"user.message","timestamp":2,"data":{"content":"not activity metadata"}}\n'
            '{"type":"session.idle","timestamp":3,"data":{}}\n',
        )
    monkeypatch.setattr(sessions, "_session_state_dir", lambda: tmp_path)
    monkeypatch.setattr(sessions, "_mux_bin", lambda mux=None: "tmux")
    monkeypatch.setattr(sessions, "_is_copilot_process", lambda pid: pid in {300, 301})
    monkeypatch.setattr(locks, "process_start_time", lambda pid: str(pid))
    parent = {300: 200, 301: 201, 200: 100, 201: 100, 100: 1}
    monkeypatch.setattr(procs, "parent_pid", parent.get)

    scans: list[set[str]] = []

    def observe(_mux: str, names: set[str]) -> list[str]:
        scans.append(names)
        return [
            "wt-tree-a|%7|200|$1:100",
            f"wt-tree-b|%8|201|$2:{100 if len(scans) % 2 else 101}",
        ]

    monkeypatch.setattr(batch, "_panes", observe)
    request: list[dict[str, Any]] = [
        {"session_id": native, "worktree_id": tree} for native, tree, _ in identities
    ]
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(request)))
    assert cli.main(["session-binding", "--activity-batch-stdin"]) == 0
    (row,) = json.loads(capfd.readouterr().out)["rows"]
    assert row["session_id"] == "native-a"
    assert row["events"][1] == {"type": "user.message", "timestamp": 2, "data": {}}
    assert scans == [{"wt-tree-a", "wt-tree-b"}] * 2

    request[0]["prior"] = [row["binding"], row["fingerprint"]]
    (unchanged,) = batch.read_batch(StringIO(json.dumps(request)))["rows"]
    assert unchanged["events"] is None
    with (tmp_path / "native-a" / "events.jsonl").open("a") as stream:
        stream.write('{"type":"tool.execution_start"')
    assert not batch.read_batch(StringIO(json.dumps(request)))["rows"]
