"""Tests for in-place events.jsonl reasoning pruning and finalized-worktree compression."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from agent_logger.config import Config
from agent_logger.sync import compact, events_prune


def _event(
    idx: int,
    ev_type: str,
    data: dict[str, object],
    *,
    parent: str | None = None,
) -> str:
    return json.dumps(
        {
            "id": f"ev-{idx}",
            "parentId": parent if parent is not None else (f"ev-{idx - 1}" if idx > 0 else None),
            "type": ev_type,
            "timestamp": "2026-12-01T00:00:00.000Z",
            "data": data,
        },
        separators=(",", ":"),
    )


def _assistant_data(text: str, *, payload_size: int = 2048) -> dict[str, object]:
    return {
        "messageId": f"msg-{text}",
        "content": text,
        "toolRequests": [{"toolCallId": "tc-1", "name": "view"}],
        "reasoningBlocks": {"encrypted": "R" * payload_size},
        "encryptedContent": "E" * payload_size,
        "reasoningOpaque": "O" * 256,
    }


def _age_file(path: Path, seconds_ago: float = 600.0) -> None:
    past = time.time() - seconds_ago
    os.utime(path, (past, past))


def test_truncate_before_context_cleared_preserves_active_window_and_graph(tmp_path: Path) -> None:
    session_dir = tmp_path / "sess-1"
    session_dir.mkdir()
    events_path = session_dir / "events.jsonl"
    lines = [
        _event(0, "session.start", {"cwd": "/repo"}),
        _event(1, "assistant.message", _assistant_data("old-1")),
        _event(2, "assistant.message", _assistant_data("old-2")),
        _event(3, "session.context_cleared", {"messagesCleared": 2}),
        _event(4, "assistant.message", _assistant_data("active-1")),
    ]
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _age_file(events_path)

    backup_dir = tmp_path / "backups"
    dry = events_prune.truncate_superseded_reasoning(events_path, dry_run=True)
    assert dry.boundary_type == "context_cleared"
    assert dry.cutoff_line == 3
    assert dry.messages_truncated == 2
    assert dry.fields_removed == 6
    assert dry.bytes_saved > 8000

    res = events_prune.truncate_superseded_reasoning(events_path, backup_dir=backup_dir)
    assert res.skipped_reason is None
    assert res.messages_truncated == 2
    assert res.bytes_saved == dry.bytes_saved
    assert res.backup_path is not None and res.backup_path.is_file()

    reloaded = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    assert len(reloaded) == 5
    # Graph IDs, parentIds, visible content, and toolRequests remain intact.
    assert [e["id"] for e in reloaded] == [f"ev-{i}" for i in range(5)]
    assert [e["parentId"] for e in reloaded] == [None, "ev-0", "ev-1", "ev-2", "ev-3"]
    for old_ev in (reloaded[1], reloaded[2]):
        assert old_ev["data"]["content"].startswith("old-")
        assert old_ev["data"]["toolRequests"] == [{"toolCallId": "tc-1", "name": "view"}]
        for key in events_prune.ENCRYPTED_REASONING_KEYS:
            assert key not in old_ev["data"]
    # Active-window assistant message retains full encrypted reasoning.
    active_ev = reloaded[4]
    assert active_ev["data"]["content"] == "active-1"
    for key in events_prune.ENCRYPTED_REASONING_KEYS:
        assert key in active_ev["data"]


def test_truncate_respects_compaction_safety_tail_and_ignores_failed_compaction(tmp_path: Path) -> None:
    events_path = tmp_path / "events.jsonl"
    lines = [_event(0, "session.start", {})]
    for i in range(1, 6):
        lines.append(_event(i, "assistant.message", _assistant_data(f"m-{i}")))
    lines.append(
        _event(6, "session.compaction_complete", {"success": True, "outcome": "applied"})
    )
    lines.append(_event(7, "assistant.message", _assistant_data("post-1")))
    lines.append(
        _event(8, "session.compaction_complete", {"success": False, "outcome": "failed"})
    )
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _age_file(events_path)

    res = events_prune.truncate_superseded_reasoning(
        events_path, compaction_tail_keep=2, dry_run=False
    )
    assert res.boundary_type == "compaction_complete"
    # Assistant messages 1, 2, 3 are pruned; messages 4, 5 (safety tail) and 7 (post) stay intact.
    assert res.messages_truncated == 3
    reloaded = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    for idx in (1, 2, 3):
        assert "reasoningBlocks" not in reloaded[idx]["data"]
    for idx in (4, 5, 7):
        assert "reasoningBlocks" in reloaded[idx]["data"]


def test_active_writer_guard_skips_recently_modified_file(tmp_path: Path) -> None:
    events_path = tmp_path / "events.jsonl"
    lines = [
        _event(0, "assistant.message", _assistant_data("old")),
        _event(1, "session.context_cleared", {}),
    ]
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    # File was just written -> must be refused as active_writer.
    res = events_prune.truncate_superseded_reasoning(events_path, min_idle_seconds=300.0)
    assert res.skipped_reason == "active_writer"
    assert res.bytes_saved == 0


def test_compress_finalized_worktree_events_fails_closed_and_filters_roster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copilot_dir = tmp_path / ".copilot"
    state_root = copilot_dir / "session-state"
    logger_home = tmp_path / ".agent-logger"
    logger_home.mkdir()

    def _make_session(sid: str, cwd: str, *, idle: bool = True) -> Path:
        sdir = state_root / sid
        sdir.mkdir(parents=True)
        (sdir / "workspace.yaml").write_text(
            f"cwd: {cwd}\nupdated_at: 2026-12-01T00:00:00Z\n",
            encoding="utf-8",
        )
        ev_file = sdir / "events.jsonl"
        ev_file.write_text(
            "\n".join(
                [
                    _event(0, "session.start", {"cwd": cwd}),
                    _event(1, "assistant.message", _assistant_data("work", payload_size=4096)),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        if idle:
            _age_file(ev_file)
        return ev_file

    active_wt = str(tmp_path / "repo.worktrees" / "active-wt")
    finalized_wt = str(tmp_path / "repo.worktrees" / "finalized-wt")
    regular_dir = str(tmp_path / "plain-repo")

    ev_active = _make_session("s-active", active_wt)
    ev_finalized = _make_session("s-finalized", finalized_wt)
    ev_live_writer = _make_session("s-busy", finalized_wt, idle=False)
    ev_plain = _make_session("s-plain", regular_dir)

    cfg = Config({"sync": {"source": str(copilot_dir)}}, logger_home)

    # 1. Fail closed when roster cannot be resolved.
    monkeypatch.setattr(events_prune, "_resolve_roster_fail_closed", lambda: None)
    blocked = events_prune.compress_finalized_worktree_events(
        cfg, min_size_mb=0.0, dry_run=False
    )
    assert blocked.roster_unresolved is True
    assert blocked.compressed == 0
    assert "reasoningBlocks" in ev_finalized.read_text(encoding="utf-8")

    # 2. With authoritative roster containing only active_wt, only s-finalized compresses.
    roster = {compact._normalize_path(active_wt)}
    res = events_prune.compress_finalized_worktree_events(
        cfg, min_size_mb=0.0, dry_run=False, tracked_paths=roster
    )
    assert res.roster_unresolved is False
    assert res.skipped_tracked == 1
    assert res.skipped_not_worktree == 1
    assert res.skipped_active == 1
    assert res.eligible == 1
    assert res.compressed == 1
    assert res.bytes_saved > 7000

    assert "reasoningBlocks" not in ev_finalized.read_text(encoding="utf-8")
    assert "reasoningBlocks" in ev_active.read_text(encoding="utf-8")
    assert "reasoningBlocks" in ev_live_writer.read_text(encoding="utf-8")
    assert "reasoningBlocks" in ev_plain.read_text(encoding="utf-8")


def test_cli_prune_reasoning_session_dry_run_and_apply(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_logger.sync import engine

    copilot_dir = tmp_path / ".copilot"
    sdir = copilot_dir / "session-state" / "cli-sess-1"
    sdir.mkdir(parents=True)
    ev_file = sdir / "events.jsonl"
    ev_file.write_text(
        "\n".join(
            [
                _event(0, "session.start", {}),
                _event(1, "assistant.message", _assistant_data("before", payload_size=2048)),
                _event(2, "session.context_cleared", {}),
                _event(3, "assistant.message", _assistant_data("after", payload_size=2048)),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _age_file(ev_file)

    logger_home = tmp_path / ".agent-logger"
    logger_home.mkdir()
    cfg = Config({"sync": {"source": str(copilot_dir)}}, logger_home)
    monkeypatch.setattr(engine, "load_config", lambda **_: cfg)

    rc = engine.main(["prune-reasoning", "--session", "cli-sess-1", "--dry-run", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["messages_truncated"] == 1
    assert payload["dry_run"] is True
    assert "reasoningBlocks" in ev_file.read_text(encoding="utf-8")

    rc2 = engine.main(["prune-reasoning", "--session", "cli-sess-1", "--json"])
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["messages_truncated"] == 1
    assert payload2["bytes_saved"] > 3000
    reloaded = [json.loads(line) for line in ev_file.read_text(encoding="utf-8").splitlines()]
    assert "reasoningBlocks" not in reloaded[1]["data"]
    assert "reasoningBlocks" in reloaded[3]["data"]


def test_preserves_plaintext_reasoning_blocks_and_requires_applied_outcome(tmp_path: Path) -> None:
    events_path = tmp_path / "events.jsonl"
    mixed_data: dict[str, object] = {
        "messageId": "msg-mixed",
        "content": "hi",
        "reasoningBlocks": {
            "blocks": [
                {"type": "thinking", "thinking": "visible reasoning", "signature": "S" * 512},
                {"type": "redacted_thinking", "encrypted_content": "E" * 2048},
            ]
        },
        "encryptedContent": "X" * 2048,
    }
    lines = [
        _event(0, "session.start", {}),
        _event(1, "assistant.message", mixed_data),
        # Missing outcome must NOT qualify as an applied compaction boundary.
        _event(2, "session.compaction_complete", {"success": True}),
    ]
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _age_file(events_path)

    skipped = events_prune.truncate_superseded_reasoning(events_path, compaction_tail_keep=0)
    assert skipped.skipped_reason == "no_superseded_boundary"

    # Append a real context_cleared boundary and verify plaintext thinking survives.
    lines.append(_event(3, "session.context_cleared", {"messagesCleared": 1}))
    events_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _age_file(events_path)

    res = events_prune.truncate_superseded_reasoning(events_path)
    assert res.skipped_reason is None
    assert res.messages_truncated == 1
    reloaded = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
    msg_data = reloaded[1]["data"]
    assert "encryptedContent" not in msg_data
    assert msg_data["reasoningBlocks"] == {
        "blocks": [{"type": "thinking", "thinking": "visible reasoning"}]
    }
