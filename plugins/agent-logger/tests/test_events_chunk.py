"""Tests for ``agent_logger.sync.events_chunk`` and ``session-sync chunk-events``."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any

import pytest

from agent_logger import journal_chain
from agent_logger.config import Config
from agent_logger.sync import engine, events_chunk
from agent_logger.sync.events_chunk import (
    chunk_inactive_sessions,
    chunk_session,
    repair_chunked_sessions,
    repair_session_head,
    restore_events_backup,
)
from agent_logger.sync.events_chunk_recovery import (
    count_head_window_events,
    is_durable_root_compaction_complete,
    is_durable_root_context_cleared,
)
from agent_logger.sync.events_chunk_schema import make_journal_link_line, mark_checkpoint
from agent_logger.usage_progress import read_transcript_progress


def _ev(
    event_type: str,
    data: dict[str, Any],
    *,
    event_id: str | None = None,
    parent_id: str | None = None,
    ts: str = "2026-01-01T00:00:00.000Z",
    **extra: Any,
) -> bytes:
    obj: dict[str, Any] = {
        "id": event_id or str(uuid.uuid4()),
        "timestamp": ts,
        "parentId": parent_id,
        "type": event_type,
        "data": data,
        **extra,
    }
    return (json.dumps(obj, separators=(",", ":")) + "\n").encode("utf-8")


def _make_session(
    root: Path,
    sid: str,
    raw_lines: list[bytes],
    *,
    age_seconds: float = 3600.0,
) -> Path:
    sdir = root / sid
    sdir.mkdir(parents=True, exist_ok=True)
    events = sdir / "events.jsonl"
    events.write_bytes(b"".join(raw_lines))
    old = time.time() - age_seconds
    os.utime(events, (old, old))
    (sdir / "workspace.yaml").write_text(f"id: {sid}\ncwd: {root}\n", encoding="utf-8")
    return sdir


def _sample_history(sid: str, *, filler_count: int = 12) -> tuple[list[bytes], str]:
    skill_body = "This is a reusable skill body referenced after context clear."
    skill_cid = "sha256:" + hashlib.sha256(skill_body.encode("utf-8")).hexdigest()
    asset_id = "asset-abc-123"
    lines: list[bytes] = [
        _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"}),
        _ev("session.model_change", {"newModel": "gpt-test", "source": "sdk"}),
        _ev("session.mode_changed", {"newMode": "agent"}),
        _ev("session.response_limits_changed", {"responseLimits": {"maxOutputTokens": 4096}}),
        _ev("session.todos_changed", {"todos": [{"id": "t1", "status": "open"}]}),
        _ev("session.memory_changed", {"summary": "remembered state"}),
        _ev("system.message", {"role": "system", "content": "sys-v1"}),
        _ev("instruction.update", {"name": "sandbox-guidance", "content": "rules-v1"}),
        _ev("skill.invoked", {"name": "demo-skill", "content": skill_body}),
        _ev("session.binary_asset", {"assetId": asset_id, "mimeType": "image/png", "data": "AA=="}),
    ]
    for i in range(filler_count):
        lines.append(_ev("user.message", {"content": f"old turn {i} " + ("x" * 200)}))
        lines.append(
            _ev(
                "session.usage_record",
                {"usage": {"model": "gpt-test", "inputTokens": 100 + i, "outputTokens": 10}},
            )
        )
        lines.append(_ev("hook.start", {"hookName": "preToolUse"}))
        lines.append(_ev("hook.end", {"hookName": "preToolUse"}))
    # Latest pre-boundary state updates
    lines.append(_ev("system.message", {"role": "system", "content": "sys-v2"}))
    lines.append(_ev("instruction.update", {"name": "sandbox-guidance", "content": "rules-v2"}))
    # Context reset boundary
    lines.append(_ev("session.context_cleared", {"reason": "new_context"}))
    # Active tail with skill ref, binary asset ref, legacy unknown type, bad abort reason,
    # unknown nested notification kind, hook noise, and usage record.
    lines.append(_ev("user.message", {"content": f"active turn referencing {asset_id}"}))
    lines.append(_ev("tool.execution_complete", {"assetId": asset_id, "success": True}))
    lines.append(_ev("skill.invoked_ref", {"name": "demo-skill", "contentId": skill_cid}))
    lines.append(_ev("model.messages_snapshot", {"legacy": True}))
    lines.append(_ev("abort", {"reason": "subagent_cancelled"}))
    lines.append(_ev("abort", {"reason": "user_abort"}))
    lines.append(_ev("system.notification", {"kind": {"type": "future_unknown_kind"}}))
    lines.append(_ev("hook.start", {"hookName": "tailHook"}))
    lines.append(
        _ev(
            "session.usage_record",
            {"usage": {"model": "gpt-test", "inputTokens": 999, "outputTokens": 50}},
        )
    )
    lines.append(_ev("assistant.message", {"content": "active reply"}))
    return lines, skill_cid


def test_chunk_session_splits_verifies_backup_and_preserves_history(tmp_path: Path) -> None:
    state = tmp_path / "copilot" / "session-state"
    backups = tmp_path / "logger-home" / "events-backups"
    sid = "sess-chunk-1"
    raw_lines, skill_cid = _sample_history(sid, filler_count=16)
    original_bytes = b"".join(raw_lines)
    original_sha = hashlib.sha256(original_bytes).hexdigest()
    sdir = _make_session(state, sid, raw_lines)

    res = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=2500,
        min_idle_seconds=60.0,
        backup_root=backups,
        dry_run=False,
        verify=True,
    )

    assert res.status == "chunked"
    assert res.verified_conservation is True
    assert len(res.segments) >= 3
    assert res.anchored_skill_bodies == 1
    assert res.anchored_binary_assets == 1
    assert res.dropped_unknown_in_head == 3  # model.messages_snapshot + bad abort + unknown notification
    assert res.final_bytes is not None and res.final_bytes < res.original_bytes

    # 1. Verify pre-chunk ZIP backup outside session-state
    assert res.backup is not None
    backup_zip = Path(res.backup.path)
    assert backup_zip.is_file()
    assert backup_zip.parent == backups / sid
    assert res.backup.original_sha256 == original_sha
    with zipfile.ZipFile(backup_zip, "r") as zf:
        assert zf.testzip() is None
        assert zf.read("events.jsonl") == original_bytes
        manifest = json.loads(zf.read("backup-manifest.json").decode("utf-8"))
        assert manifest["session_id"] == sid
        assert manifest["original_sha256"] == original_sha
        assert manifest["head_previous_file"] is None

    # 2. Verify archived segment framing (events.1 has no link; events.2..N have link + session.start checkpoint)
    seg1_first = json.loads((sdir / "events.1.jsonl").read_bytes().splitlines()[0])
    assert seg1_first["type"] == "session.start"
    assert "checkpoint" not in seg1_first
    for idx in range(2, len(res.segments) + 1):
        seg_lines = (sdir / f"events.{idx}.jsonl").read_bytes().splitlines()
        link = json.loads(seg_lines[0])
        cp_start = json.loads(seg_lines[1])
        first_orig = json.loads(seg_lines[2])
        assert link["type"] == "session.journal_link"
        assert link.get("checkpoint") is not True
        assert link["data"]["previousFile"] == f"events.{idx - 1}.jsonl"
        assert link["data"]["sessionId"] == sid
        assert cp_start["type"] == "session.start"
        assert cp_start["checkpoint"] is True
        assert first_orig.get("checkpoint") is not True

    # 3. Verify compact head framing, skill/asset anchors, and Skip filtering
    head_lines = [json.loads(ln) for ln in (sdir / "events.jsonl").read_bytes().splitlines()]
    assert head_lines[0]["type"] == "session.journal_link"
    assert head_lines[0]["data"]["previousFile"] == f"events.{len(res.segments)}.jsonl"
    assert head_lines[1]["type"] == "session.start"
    assert all(ev.get("checkpoint") is True for ev in head_lines[1:])
    head_types = [ev["type"] for ev in head_lines[1:]]
    assert "model.messages_snapshot" not in head_types
    assert "hook.start" not in head_types
    assert "session.usage_record" not in head_types
    # Only valid abort reason kept
    aborts = [ev for ev in head_lines[1:] if ev["type"] == "abort"]
    assert [a["data"]["reason"] for a in aborts] == ["user_abort"]
    # Skill body anchored strictly before skill.invoked_ref
    skill_def_idx = next(i for i, ev in enumerate(head_lines) if ev["type"] == "skill.invoked")
    skill_ref_idx = next(i for i, ev in enumerate(head_lines) if ev["type"] == "skill.invoked_ref")
    assert skill_def_idx < skill_ref_idx
    assert head_lines[skill_ref_idx]["data"]["contentId"] == skill_cid
    # Binary asset anchored before tail
    asset_def_idx = next(i for i, ev in enumerate(head_lines) if ev["type"] == "session.binary_asset")
    clear_idx = next(i for i, ev in enumerate(head_lines) if ev["type"] == "session.context_cleared")
    assert asset_def_idx < clear_idx
    # Latest system.message and pre-boundary state snapshots retained
    sys_msgs = [ev["data"]["content"] for ev in head_lines[1:] if ev["type"] == "system.message"]
    assert sys_msgs == ["sys-v2"]
    for required_state in (
        "session.response_limits_changed",
        "session.todos_changed",
        "session.memory_changed",
    ):
        assert required_state in head_types

    # 4. Verify 100% conservation via agent_logger.journal_chain and read_transcript_progress
    reconstructed = "".join(journal_chain.iter_session_history(sdir)).encode("utf-8")
    assert reconstructed == original_bytes
    cache = tmp_path / "usage-cache"
    while True:
        prog = read_transcript_progress(sdir, sid, cache, byte_budget=2048, event_budget=10)
        if prog.complete:
            break
    total_in = sum(r["values"]["input_tokens"] * r.get("multiplicity", 1) for r in prog.records)
    expected_in = sum(100 + i for i in range(16)) + 999
    assert total_in == expected_in


def test_restore_events_backup_reverts_cleanly_and_rejects_mismatch(tmp_path: Path) -> None:
    state = tmp_path / "copilot" / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-restore-1"
    raw_lines, _ = _sample_history(sid, filler_count=10)
    original_bytes = b"".join(raw_lines)
    sdir = _make_session(state, sid, raw_lines)

    res = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=2000,
        min_idle_seconds=60.0,
        backup_root=backups,
    )
    assert res.status == "chunked" and res.backup is not None
    backup_zip = Path(res.backup.path)
    created_segs = [s.name for s in res.segments]
    assert len(created_segs) >= 2

    # Wrong session directory must be refused
    other_dir = _make_session(state, "other-session", raw_lines[:2])
    bad = restore_events_backup(backup_zip, other_dir)
    assert bad.status == "failed"
    assert "does not match" in bad.reason

    # Valid restore reverts events.jsonl byte-for-byte and removes chunked segments
    restored = restore_events_backup(backup_zip, sdir)
    assert restored.status == "restored"
    assert restored.restored_bytes == len(original_bytes)
    assert sorted(restored.removed_segments) == sorted(created_segs)
    assert (sdir / "events.jsonl").read_bytes() == original_bytes
    assert list(sdir.glob("events.*.jsonl")) == []


def test_incremental_rechunk_preserves_prior_segments_and_backups(tmp_path: Path) -> None:
    state = tmp_path / "copilot" / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-inc-1"
    raw_lines, _ = _sample_history(sid, filler_count=10)
    sdir = _make_session(state, sid, raw_lines)

    r1 = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=3000,
        min_idle_seconds=0.0,
        backup_root=backups,
    )
    assert r1.status == "chunked" and r1.backup is not None
    first_seg_count = len(r1.segments)

    # Simulate Copilot CLI appending new non-checkpoint events to the compact head
    extra = [
        _ev("session.resume", {"resumeTime": "2026-01-02T00:00:00.000Z"}),
        _ev("user.message", {"content": "follow-up turn"}),
        _ev("assistant.message", {"content": "follow-up answer"}),
    ]
    with open(sdir / "events.jsonl", "ab") as fh:
        fh.writelines(extra)

    r2 = chunk_session(
        sdir,
        threshold_bytes=100,
        max_chunk_bytes=3000,
        min_idle_seconds=0.0,
        backup_root=backups,
    )
    assert r2.status == "chunked" and r2.verified_conservation
    assert r2.backup is not None
    # Earlier backup is preserved (never overwritten)
    assert r2.backup.path != r1.backup.path
    assert len(list((backups / sid).glob("events-*.zip"))) == 2
    assert r2.segments[0].name == f"events.{first_seg_count + 1}.jsonl"
    assert r2.segments[0].previous_file == f"events.{first_seg_count}.jsonl"

    # Full history across original + incremental segments matches byte-for-byte
    full = "".join(journal_chain.iter_session_history(sdir)).encode("utf-8")
    assert full == b"".join(raw_lines) + b"".join(extra)


def test_incremental_rechunk_resolves_skill_and_asset_from_prior_chunks(tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    sid = "sess-inc-prior-ref"
    early_skill = "Skill archived only in events.1.jsonl."
    early_cid = "sha256:" + hashlib.sha256(early_skill.encode("utf-8")).hexdigest()
    early_asset = "early-asset-99"
    lines: list[bytes] = [
        _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"}),
        _ev("skill.invoked", {"name": "early-skill", "content": early_skill}),
        _ev("session.binary_asset", {"assetId": early_asset, "mimeType": "image/png", "data": "AA=="}),
        _ev("user.message", {"content": "old turn " + ("x" * 600)}),
        _ev("session.context_cleared", {"reason": "new_context"}),
        _ev("user.message", {"content": "clean turn without refs"}),
    ]
    sdir = _make_session(state, sid, lines)
    r1 = chunk_session(sdir, threshold_bytes=400, max_chunk_bytes=2000, min_idle_seconds=0.0)
    assert r1.status == "chunked"
    # After pass 1, head does NOT contain early_skill or early_asset (they live only in events.1.jsonl).
    assert early_skill.encode("utf-8") not in (sdir / "events.jsonl").read_bytes()

    # Now append a new context_cleared + refs to early_skill and early_asset!
    appended = [
        _ev("session.context_cleared", {"reason": "new_context"}),
        _ev("skill.invoked_ref", {"name": "early-skill", "contentId": early_cid}),
        _ev("tool.execution_complete", {"assetId": early_asset, "success": True}),
    ]
    with open(sdir / "events.jsonl", "ab") as fh:
        fh.writelines(appended)

    r2 = chunk_session(sdir, threshold_bytes=100, max_chunk_bytes=2000, min_idle_seconds=0.0)
    assert r2.status == "chunked" and r2.verified_conservation
    assert r2.anchored_skill_bodies == 1 and r2.anchored_binary_assets == 1
    head_ev = [json.loads(ln) for ln in (sdir / "events.jsonl").read_bytes().splitlines()]
    assert head_ev[1]["type"] == "session.start"
    assert any(ev["type"] == "skill.invoked" for ev in head_ev[2:])
    assert any(ev["type"] == "session.binary_asset" for ev in head_ev[2:])


def test_skips_active_recent_small_and_incomplete_trailing_line(tmp_path: Path) -> None:
    state = tmp_path / "copilot" / "session-state"
    raw_lines, _ = _sample_history("s", filler_count=4)

    small = _make_session(state, "small", raw_lines[:2])
    recent = _make_session(state, "recent", raw_lines, age_seconds=0.0)
    owned = _make_session(state, "owned", raw_lines)
    (owned / f"inuse.{os.getpid()}.lock").write_text("", encoding="utf-8")
    torn = _make_session(state, "torn", raw_lines + [b'{"type":"user.message"'])

    r_small = chunk_session(small, threshold_bytes=100_000, min_idle_seconds=60.0)
    r_recent = chunk_session(recent, threshold_bytes=100, min_idle_seconds=60.0)
    r_owned = chunk_session(owned, threshold_bytes=100, min_idle_seconds=60.0)
    r_torn = chunk_session(torn, threshold_bytes=100, min_idle_seconds=60.0)

    assert (r_small.status, r_small.reason) == ("skipped", "below-threshold")
    assert (r_recent.status, r_recent.reason) == ("skipped", "recently-written")
    assert (r_owned.status, r_owned.reason) == ("skipped", f"owner-alive:{os.getpid()}")
    assert r_torn.status == "failed" and "newline" in r_torn.reason


def test_cli_chunk_events_dry_run_apply_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    copilot_dir = tmp_path / "copilot"
    state = copilot_dir / "session-state"
    home = tmp_path / "logger-home"
    home.mkdir()
    sid = "sess-cli-1"
    raw_lines, _ = _sample_history(sid, filler_count=10)
    original_bytes = b"".join(raw_lines)
    _make_session(state, sid, raw_lines)

    cfg = Config(data={"sync": {"source": str(copilot_dir)}}, home=home)
    monkeypatch.setattr(engine, "load_config", lambda **_kw: cfg)

    # Dry run does not mutate or create backups
    rc = engine.main(
        [
            "chunk-events",
            "--threshold-mb",
            "0.001",
            "--max-chunk-mb",
            "0.002",
            "--min-idle-seconds",
            "60",
            "--json",
        ]
    )
    assert rc == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert dry_out["candidates"] == 1
    assert dry_out["chunked"] == 0
    assert (state / sid / "events.jsonl").read_bytes() == original_bytes
    assert not (home / "events-backups").exists()

    # --apply creates verified ZIP backup and chunks the session
    rc = engine.main(
        [
            "chunk-events",
            "--apply",
            "--threshold-mb",
            "0.001",
            "--max-chunk-mb",
            "0.002",
            "--min-idle-seconds",
            "60",
            "--json",
        ]
    )
    assert rc == 0
    apply_out = json.loads(capsys.readouterr().out)
    assert apply_out["chunked"] == 1
    backup_path = apply_out["results"][0]["backup"]["path"]
    assert Path(backup_path).is_file()

    # --restore --apply rolls back to the exact untouched bytes
    rc = engine.main(
        [
            "chunk-events",
            "--restore",
            backup_path,
            "--session",
            sid,
            "--min-idle-seconds",
            "0",
            "--apply",
            "--json",
        ]
    )
    assert rc == 0
    restore_out = json.loads(capsys.readouterr().out)
    assert restore_out["status"] == "restored"
    assert (state / sid / "events.jsonl").read_bytes() == original_bytes
    assert list((state / sid).glob("events.*.jsonl")) == []


def test_chunk_inactive_sessions_orders_largest_first_and_respects_limit(tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    lines_small, _ = _sample_history("a-small", filler_count=4)
    lines_big, _ = _sample_history("b-big", filler_count=16)
    _make_session(state, "a-small", lines_small)
    _make_session(state, "b-big", lines_big)

    summary = chunk_inactive_sessions(
        state,
        threshold_bytes=500,
        max_chunk_bytes=3000,
        min_idle_seconds=60.0,
        backup_root=backups,
        limit=1,
        dry_run=False,
    )
    assert summary.scanned == 2
    assert summary.chunked == 1
    assert [r.session_id for r in summary.results] == ["b-big"]
    assert summary.backup_bytes > 0
    assert events_chunk.resolve_backup_root(tmp_path) == (tmp_path / "events-backups").resolve()


def test_fallback_tail_without_context_clear_and_backup_safety_guards(tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-no-clear"
    lines: list[bytes] = [
        _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"}),
        _ev("session.model_change", {"newModel": "gpt-test", "source": "sdk"}),
    ]
    for i in range(12):
        lines.append(_ev("user.message", {"content": f"turn {i} " + ("z" * 180)}))
        lines.append(_ev("assistant.message", {"content": f"reply {i} " + ("q" * 180)}))
    original_bytes = b"".join(lines)
    sdir = _make_session(state, sid, lines)

    # Refuse backup_root inside the session directory, equal to session-state,
    # inside a sibling session's subtree, or inside archived-sessions.
    archived_root = tmp_path / "archived-sessions"
    sibling_backups = state / "other-session" / "backups"
    for bad_root in (sdir / "nested-backups", state, sibling_backups, archived_root):
        bad_backup = chunk_session(
            sdir,
            threshold_bytes=500,
            max_chunk_bytes=2000,
            min_idle_seconds=60.0,
            backup_root=bad_root,
            excluded_backup_roots=(archived_root,),
        )
        assert bad_backup.status == "failed"
        assert "outside managed session stores" in bad_backup.reason

    # Fallback byte-tail chunking when no context_cleared / compaction exists
    res = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=2000,
        fallback_tail_bytes=1200,
        min_idle_seconds=60.0,
        backup_root=backups,
    )
    assert res.status == "chunked" and res.verified_conservation
    assert res.boundary_type == "fallback_tail_bytes"
    assert res.backup is not None
    assert "".join(journal_chain.iter_session_history(sdir)).encode("utf-8") == original_bytes

    # Tampered backup ZIP must be rejected without modifying live events.jsonl
    live_before = (sdir / "events.jsonl").read_bytes()
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(res.backup.path, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
        zout.writestr("backup-manifest.json", zin.read("backup-manifest.json"))
        zout.writestr("events.jsonl", b'{"tampered":true}\n')
    bad_restore = restore_events_backup(tampered, sdir)
    assert bad_restore.status == "failed"
    assert "SHA-256" in bad_restore.reason
    assert (sdir / "events.jsonl").read_bytes() == live_before


def test_child_events_and_failed_compaction_do_not_advance_boundary_or_overwrite_root_state(
    tmp_path: Path,
) -> None:
    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-root-guard"
    lines: list[bytes] = [
        _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"}),
        _ev("session.model_change", {"newModel": "root-model", "source": "sdk"}),
        # Child state updates (envelope + nested markers) must not overwrite root model
        _ev("session.model_change", {"newModel": "child-env", "source": "sdk"}, agentId="sub-1"),
        _ev("session.model_change", {"newModel": "child-data", "agentId": "sub-2"}),
        _ev("session.model_change", {"newModel": "child-sub", "subagentId": "sub-3"}),
        _ev("session.model_change", {"newModel": "child-ptc", "parentToolCallId": "call-1"}),
        # Applied root compaction sets the real boundary
        _ev("user.message", {"content": "before compaction " + ("a" * 300)}),
        _ev("session.compaction_complete", {"success": True, "outcome": "applied"}),
        _ev("user.message", {"content": "active root prompt to preserve"}),
        # Failed root compaction must NOT advance past active root prompt
        _ev("session.compaction_complete", {"success": False, "outcome": "failed"}),
        # Child resets/compactions (envelope + nested) must NOT advance root boundary
        _ev("session.context_cleared", {"reason": "new_context"}, agentId="sub-1"),
        _ev("session.context_cleared", {"reason": "new_context", "agentId": "sub-2"}),
        _ev("session.context_cleared", {"reason": "new_context", "subagentId": "sub-3"}),
        _ev("session.context_cleared", {"reason": "new_context", "parentToolCallId": "call-2"}),
        _ev(
            "session.compaction_complete",
            {"success": True, "outcome": "applied", "parentToolCallId": "call-3"},
        ),
        _ev("assistant.message", {"content": "root reply"}),
    ]
    sdir = _make_session(state, sid, lines)
    res = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=2000,
        min_idle_seconds=60.0,
        backup_root=backups,
    )
    assert res.status == "chunked" and res.verified_conservation
    assert res.boundary_type == "session.compaction_complete"

    head_events = [json.loads(ln) for ln in (sdir / "events.jsonl").read_bytes().splitlines()[1:]]
    models = [ev["data"]["newModel"] for ev in head_events if ev["type"] == "session.model_change"]
    assert models == ["root-model"]
    user_msgs = [ev["data"]["content"] for ev in head_events if ev["type"] == "user.message"]
    assert "active root prompt to preserve" in user_msgs


def test_fallback_skips_when_no_tail_boundary_fits_budget(tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    sid = "sess-no-fit"
    lines: list[bytes] = [
        _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"}),
        _ev("user.message", {"content": "single early turn"}),
        _ev("assistant.message", {"content": "x" * 3000}),
    ]
    original = b"".join(lines)
    sdir = _make_session(state, sid, lines)

    res = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=5000,
        fallback_tail_bytes=200,
        min_idle_seconds=60.0,
        backup_root=tmp_path / "backups",
    )
    assert res.status == "skipped"
    assert res.reason == "no-tail-boundary-within-budget"
    assert (sdir / "events.jsonl").read_bytes() == original
    assert not (tmp_path / "backups").exists()


def test_refuses_oversized_records_raw_and_with_framing_overhead(tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid_raw = "sess-oversized-raw"
    lines_raw: list[bytes] = [
        _ev("session.start", {"sessionId": sid_raw, "version": 1, "producer": "copilot-agent"}),
        _ev("session.context_cleared", {"reason": "new_context"}),
        _ev("assistant.message", {"content": "x" * 3000}),
    ]
    sdir_raw = _make_session(state, sid_raw, lines_raw)
    res_raw = chunk_session(
        sdir_raw, threshold_bytes=500, max_chunk_bytes=2000, min_idle_seconds=60.0, backup_root=backups
    )
    assert res_raw.status == "failed"
    assert "exceeds max_chunk_bytes" in res_raw.reason
    assert not (backups / sid_raw).exists()

    # Record fits raw in max_chunk_bytes, but total exceeds 1 segment and record + seg2 framing overflows.
    sid_frame = "sess-oversized-frame"
    lines_frame: list[bytes] = [
        _ev("session.start", {"sessionId": sid_frame, "version": 1, "producer": "copilot-agent"}),
        _ev("user.message", {"content": "a" * 800}),
        _ev("session.context_cleared", {"reason": "new_context"}),
        _ev("assistant.message", {"content": "b" * 1700}),
    ]
    sdir_frame = _make_session(state, sid_frame, lines_frame)
    res_frame = chunk_session(
        sdir_frame,
        threshold_bytes=500,
        max_chunk_bytes=2000,
        min_idle_seconds=60.0,
        backup_root=backups,
    )
    assert res_frame.status == "failed"
    assert "framing" in res_frame.reason
    assert not (backups / sid_frame).exists()


def test_restore_rejects_missing_predecessor_concurrent_append_and_redirected_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_logger.sync import events_chunk_backup

    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-restore-guards"
    raw_lines, _ = _sample_history(sid, filler_count=10)
    sdir = _make_session(state, sid, raw_lines)

    # Pass 1 and Pass 2 chunking
    r1 = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=3000, min_idle_seconds=0.0, backup_root=backups
    )
    assert r1.status == "chunked" and r1.backup is not None
    with open(sdir / "events.jsonl", "ab") as fh:
        fh.write(_ev("user.message", {"content": "pass 2 turn"}))
    r2 = chunk_session(
        sdir, threshold_bytes=100, max_chunk_bytes=3000, min_idle_seconds=0.0, backup_root=backups
    )
    assert r2.status == "chunked" and r2.backup is not None

    # Restore backup 1 (removes segments created in pass 1 and pass 2)
    rest1 = restore_events_backup(Path(r1.backup.path), sdir)
    assert rest1.status == "restored"

    # Attempting to restore backup 2 must fail because its required predecessors are gone
    before_b2 = (sdir / "events.jsonl").read_bytes()
    rest2_missing = restore_events_backup(Path(r2.backup.path), sdir)
    assert rest2_missing.status == "failed"
    assert "predecessor" in rest2_missing.reason
    assert (sdir / "events.jsonl").read_bytes() == before_b2

    # Concurrent append during extraction must abort restore and preserve appended bytes
    r3 = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=3000, min_idle_seconds=0.0, backup_root=backups
    )
    assert r3.status == "chunked" and r3.backup is not None
    appended = _ev("user.message", {"content": "appended mid-restore"})
    orig_fsync = os.fsync
    injected = False

    def _append_on_fsync(fd: int) -> None:
        nonlocal injected
        orig_fsync(fd)
        if not injected:
            injected = True
            with open(sdir / "events.jsonl", "ab") as live_fh:
                live_fh.write(appended)

    monkeypatch.setattr(os, "fsync", _append_on_fsync)
    mid_res = restore_events_backup(Path(r3.backup.path), sdir)
    assert mid_res.status == "failed"
    assert "changed during restore" in mid_res.reason
    assert (sdir / "events.jsonl").read_bytes().endswith(appended)

    # Redirected (symlink/reparse) session directory rejected by BOTH chunk_session and restore
    monkeypatch.setattr(events_chunk_backup, "is_link_or_reparse", lambda p, m: p == sdir)
    redir_chunk = chunk_session(
        sdir, threshold_bytes=100, max_chunk_bytes=3000, min_idle_seconds=0.0
    )
    assert redir_chunk.status == "skipped"
    assert redir_chunk.reason == "not-plain-directory"
    redir_restore = restore_events_backup(Path(r3.backup.path), sdir)
    assert redir_restore.status == "failed"
    assert "plain directory" in redir_restore.reason


def test_limit_skips_active_sessions_and_ctrl_c_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    big_lines, _ = _sample_history("a-active-biggest", filler_count=16)
    small_lines, _ = _sample_history("b-idle-smaller", filler_count=8)
    active_dir = _make_session(state, "a-active-biggest", big_lines)
    (active_dir / f"inuse.{os.getpid()}.lock").write_text("", encoding="utf-8")
    _make_session(state, "b-idle-smaller", small_lines)

    # --limit 1 must skip active largest session and still chunk the idle one
    summary = chunk_inactive_sessions(
        state,
        threshold_bytes=500,
        max_chunk_bytes=3000,
        min_idle_seconds=60.0,
        backup_root=backups,
        limit=1,
    )
    assert summary.skipped_active == 1
    assert summary.chunked == 1
    assert [r.session_id for r in summary.results if r.status == "chunked"] == ["b-idle-smaller"]

    # KeyboardInterrupt during staging must clean up and propagate (never swallowed)
    sid_ci = "c-cancel"
    ci_lines, _ = _sample_history(sid_ci, filler_count=8)
    ci_dir = _make_session(state, sid_ci, ci_lines)

    def _raise_interrupt(*_a: object, **_kw: object) -> None:
        raise KeyboardInterrupt()

    monkeypatch.setattr(os, "fsync", _raise_interrupt)
    with pytest.raises(KeyboardInterrupt):
        chunk_session(
            ci_dir,
            threshold_bytes=500,
            max_chunk_bytes=3000,
            min_idle_seconds=60.0,
            backup_root=None,
        )
    assert list(ci_dir.glob(".*.tmp")) == []
    assert list(ci_dir.glob("inuse.*")) == []


def test_sequential_packing_allows_large_seg1_record_and_commit_rechecks_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_logger.sync import events_chunk_backup

    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-pack-seg1"
    # Large record fits in unframed segment 1 (<= 2000), while later short records
    # spill into segment 2 (framed). Would have failed a naive global-max check.
    lines: list[bytes] = [
        _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"}),
        _ev("user.message", {"content": "L" * 1450}),
        _ev("session.context_cleared", {"reason": "new_context"}),
        _ev("user.message", {"content": "s" * 300}),
        _ev("assistant.message", {"content": "r" * 300}),
    ]
    sdir = _make_session(state, sid, lines)

    # Direct call to create_events_backup must reject destination inside session-state
    with pytest.raises(events_chunk.BackupError, match="outside managed session stores"):
        events_chunk_backup.create_events_backup(
            sdir / "events.jsonl",
            state,
            session_id=sid,
            head_previous_file=None,
            max_chunk_bytes=2000,
        )

    # Writer opened during staging (session_is_idle returns False on 2nd check) aborts commit
    idle_calls = 0

    def _idle_then_busy(*_a: object, **_kw: object) -> bool:
        nonlocal idle_calls
        idle_calls += 1
        return idle_calls == 1

    monkeypatch.setattr(events_chunk, "session_is_idle", _idle_then_busy)
    aborted = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=2000,
        min_idle_seconds=60.0,
        backup_root=None,
    )
    assert aborted.status == "failed"
    assert "active or open" in aborted.reason
    assert list(sdir.glob("events.*.jsonl")) == []
    assert list(sdir.glob("inuse.*")) == []

    # With normal idleness, sequential packing succeeds with events.1.jsonl + events.2.jsonl
    monkeypatch.setattr(events_chunk, "session_is_idle", lambda *_a, **_kw: True)
    ok = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=2000,
        min_idle_seconds=60.0,
        backup_root=backups,
    )
    assert ok.status == "chunked" and ok.verified_conservation
    assert len(ok.segments) == 2
    assert all(seg.bytes <= 2000 for seg in ok.segments)
    assert list(sdir.glob("inuse.*")) == []
    assert "".join(journal_chain.iter_session_history(sdir)).encode("utf-8") == b"".join(lines)


def test_post_swap_interrupt_preserves_segments_and_reused_predecessor_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat

    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-post-swap"
    raw_lines, _ = _sample_history(sid, filler_count=10)
    original_bytes = b"".join(raw_lines)
    sdir = _make_session(state, sid, raw_lines)

    # 1. Reused predecessor segment filenames with different content must be rejected
    r1 = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=2500, min_idle_seconds=0.0, backup_root=backups
    )
    assert r1.status == "chunked" and r1.backup is not None
    if os.name != "nt":
        mode = stat.S_IMODE(Path(r1.backup.path).stat().st_mode)
        assert mode == 0o600
    with open(sdir / "events.jsonl", "ab") as fh:
        fh.write(_ev("user.message", {"content": "turn after pass 1"}))
    r2 = chunk_session(
        sdir, threshold_bytes=100, max_chunk_bytes=2500, min_idle_seconds=0.0, backup_root=backups
    )
    assert r2.status == "chunked" and r2.backup is not None

    # Restore backup 1, then re-chunk with a DIFFERENT max_chunk_bytes so events.1..N exist
    # with the same names (or overlapping names) but different content/digests.
    assert restore_events_backup(Path(r1.backup.path), sdir).status == "restored"
    r1_alt = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=2200, min_idle_seconds=0.0, backup_root=backups
    )
    assert r1_alt.status == "chunked"
    reused_res = restore_events_backup(Path(r2.backup.path), sdir)
    assert reused_res.status == "failed"
    assert "predecessor" in reused_res.reason

    from agent_logger.sync.provenance import durable_replace as orig_replace

    # 2. KeyboardInterrupt IMMEDIATELY inside durable_replace(head_tmp, events_path)
    #    after rename completes must NOT delete the newly published segments.
    sid2 = "sess-interrupt-after-swap"
    sdir2 = _make_session(state, sid2, raw_lines)

    def _interrupt_on_head_replace(src: Path, dst: Path) -> None:
        orig_replace(src, dst)
        if dst == sdir2 / "events.jsonl":
            raise KeyboardInterrupt()

    monkeypatch.setattr(events_chunk, "durable_replace", _interrupt_on_head_replace)
    with pytest.raises(KeyboardInterrupt):
        chunk_session(
            sdir2,
            threshold_bytes=500,
            max_chunk_bytes=2500,
            min_idle_seconds=0.0,
            backup_root=None,
            verify=True,
        )
    monkeypatch.setattr(events_chunk, "durable_replace", orig_replace)

    # New head and all referenced archived segments must remain intact and readable!
    segs = list(sdir2.glob("events.*.jsonl"))
    assert segs != []
    if os.name != "nt":
        assert stat.S_IMODE((sdir2 / "events.jsonl").stat().st_mode) == 0o600
        for seg in segs:
            assert stat.S_IMODE(seg.stat().st_mode) == 0o600
    assert "".join(journal_chain.iter_session_history(sdir2)).encode("utf-8") == original_bytes
    assert list(sdir2.glob("inuse.*")) == []


def test_failed_head_rename_cleans_moved_segments_and_manifest_mismatch_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-rename-fail"
    raw_lines, _ = _sample_history(sid, filler_count=10)
    original_bytes = b"".join(raw_lines)
    sdir = _make_session(state, sid, raw_lines)

    from agent_logger.sync.provenance import durable_replace as orig_replace

    # 1. Ordinary OSError on durable_replace(head_tmp, events.jsonl) while head_tmp still exists
    #    must clean up moved_segments so a retry succeeds cleanly.

    def _fail_head_replace(src: Path, dst: Path) -> None:
        if dst == sdir / "events.jsonl":
            raise PermissionError("simulated sharing violation")
        orig_replace(src, dst)

    monkeypatch.setattr(events_chunk, "durable_replace", _fail_head_replace)
    failed = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=2500, min_idle_seconds=0.0, backup_root=None
    )
    monkeypatch.setattr(events_chunk, "durable_replace", orig_replace)
    assert failed.status == "failed"
    assert "sharing violation" in failed.reason
    assert list(sdir.glob("events.*.jsonl")) == []
    assert (sdir / "events.jsonl").read_bytes() == original_bytes

    # Retry succeeds now that no orphaned segments were left behind.
    ok = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=2500, min_idle_seconds=0.0, backup_root=backups
    )
    assert ok.status == "chunked" and ok.verified_conservation

    # 2. Backup with valid SHA-256 but inconsistent manifest (head_previous_file=None while
    #    extracted head actually links to events.N.jsonl) must be rejected before swap/delete.
    with open(sdir / "events.jsonl", "ab") as fh:
        fh.write(_ev("user.message", {"content": "turn 2"}))
    ok2 = chunk_session(
        sdir, threshold_bytes=100, max_chunk_bytes=2500, min_idle_seconds=0.0, backup_root=backups
    )
    assert ok2.status == "chunked" and ok2.backup is not None
    inconsistent_zip = tmp_path / "inconsistent.zip"
    with zipfile.ZipFile(ok2.backup.path, "r") as zin, zipfile.ZipFile(inconsistent_zip, "w") as zout:
        manifest = json.loads(zin.read("backup-manifest.json").decode("utf-8"))
        manifest["head_previous_file"] = None
        manifest["predecessor_digests"] = None
        zout.writestr("backup-manifest.json", json.dumps(manifest))
        zout.writestr("events.jsonl", zin.read("events.jsonl"))

    segs_before = sorted(p.name for p in sdir.glob("events.*.jsonl"))
    bad_restore = restore_events_backup(inconsistent_zip, sdir)
    assert bad_restore.status == "failed"
    assert "does not match manifest head_previous_file" in bad_restore.reason
    assert sorted(p.name for p in sdir.glob("events.*.jsonl")) == segs_before


def test_cli_chunk_events_preserves_history_under_essential_and_default_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_logger.sync.targets.filesystem import LocalTarget

    copilot_dir = tmp_path / "copilot"
    state = copilot_dir / "session-state"
    home = tmp_path / "logger-home"
    home.mkdir()
    essential_dest = tmp_path / "sync-dest-essential"
    sync_dest = tmp_path / "sync-dest"
    sid = "sess-sync-roundtrip"
    raw_lines, _ = _sample_history(sid, filler_count=10)
    original_bytes = b"".join(raw_lines)
    _make_session(state, sid, raw_lines)

    # 1. sync.session_files=essential allows chunk-events and preserves 100% history on sync
    essential_cfg = Config(
        data={
            "sync": {
                "source": str(copilot_dir),
                "target": "local",
                "session_files": "essential",
                "usage_capture": False,
                "targets": {"local": {"path": str(essential_dest)}},
            }
        },
        home=home,
    )
    monkeypatch.setattr(engine, "load_config", lambda **_kw: essential_cfg)
    monkeypatch.setattr(engine, "_machine", lambda _cfg: "test-machine")
    rc = engine.main(
        [
            "chunk-events",
            "--apply",
            "--threshold-mb",
            "0.001",
            "--max-chunk-mb",
            "0.002",
            "--min-idle-seconds",
            "60",
            "--json",
        ]
    )
    assert rc == 0
    chunk_payload = json.loads(capsys.readouterr().out)
    assert chunk_payload["chunked"] == 1

    assert engine.run_sync(essential_cfg) == 0
    _ = capsys.readouterr()
    synced_essential = essential_dest / "test-machine" / "session-state" / sid
    reconstructed_essential = "".join(
        journal_chain.iter_session_history(synced_essential)
    ).encode("utf-8")
    assert reconstructed_essential == original_bytes

    # 2. Normal sync (session_files=all): push -> iter_session_history also preserves 100%
    target = LocalTarget({"path": str(sync_dest)})
    push_res = target.push(copilot_dir, "test-machine")
    assert push_res.ok
    synced_session = sync_dest / "test-machine" / "session-state" / sid
    reconstructed = "".join(journal_chain.iter_session_history(synced_session)).encode("utf-8")
    assert reconstructed == original_bytes


def _write_recovery_checkpoint(
    session_dir: Path,
    agent_dir_name: str,
    record: dict[str, Any],
) -> Path:
    cp_dir = session_dir / "recovery" / "agents" / agent_dir_name
    cp_dir.mkdir(parents=True, exist_ok=True)
    cp_path = cp_dir / "checkpoint.json"
    cp_path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return cp_path


def test_chunk_preserves_multi_rollover_window_ordinals_and_reduced_compactions(
    tmp_path: Path,
) -> None:
    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-multi-rollover"
    lines: list[bytes] = [
        _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"}),
        _ev("session.model_change", {"newModel": "gpt-test", "source": "sdk"}),
    ]
    clear_ids: list[str] = []
    compaction_ids: list[str] = []
    for w in range(1, 7):
        lines.append(_ev("user.message", {"content": f"window {w} work " + ("x" * 220)}))
        if w in (2, 4, 5):
            cid = f"comp-{w}"
            compaction_ids.append(cid)
            lines.append(
                _ev(
                    "session.compaction_complete",
                    {
                        "success": True,
                        "outcome": "applied",
                        "preCompactionTokens": 120_000,
                        "postCompactionTokens": 25_000,
                        "summaryContent": f"giant summary {w} " + ("S" * 600),
                    },
                    event_id=cid,
                )
            )
        # Ephemeral and child-owned clears must NOT advance the durable root window ordinal.
        if w == 3:
            lines.append(
                _ev(
                    "session.context_cleared",
                    {"reason": "ephemeral"},
                    event_id="clear-ephemeral",
                    ephemeral=True,
                )
            )
            lines.append(
                _ev(
                    "session.context_cleared",
                    {"reason": "child"},
                    event_id="clear-child",
                    agentId="sub-1",
                )
            )
        clear_id = f"clear-{w}"
        clear_ids.append(clear_id)
        lines.append(
            _ev(
                "session.context_cleared",
                {
                    "reason": "new_context",
                    "initialMessage": f"prompt body {w} " + ("P" * 500),
                },
                event_id=clear_id,
            )
        )
    lines.append(_ev("user.message", {"content": "active window 6 turn"}))
    lines.append(_ev("assistant.message", {"content": "active window 6 reply"}))

    original_bytes = b"".join(lines)
    sdir = _make_session(state, sid, lines)
    _write_recovery_checkpoint(
        sdir,
        sid,
        {
            "agent_session_id": sid,
            "writer_window": 5,
            "binding": {"source_window": 5, "target_window": 6},
        },
    )
    # Sub-agent recovery checkpoint with a higher window must not falsely block root chunking.
    _write_recovery_checkpoint(
        sdir,
        "sub-agent-1",
        {"agent_session_id": "sub-agent-1", "writer_window": 99},
    )

    res = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=3000,
        min_idle_seconds=60.0,
        backup_root=backups,
        verify=True,
    )
    assert res.status == "chunked"
    assert res.verified_conservation is True
    assert res.boundary_type == "session.context_cleared"

    head_events = [json.loads(ln) for ln in (sdir / "events.jsonl").read_bytes().splitlines()[1:]]
    assert all(ev.get("checkpoint") is True for ev in head_events)

    head_clears = [ev for ev in head_events if is_durable_root_context_cleared(ev)]
    assert [ev["id"] for ev in head_clears] == clear_ids
    # Superseded clears (1..5) have large initialMessage stripped; latest boundary (6) kept verbatim.
    for prior_clear in head_clears[:-1]:
        assert "initialMessage" not in prior_clear["data"]
        assert prior_clear["data"]["reason"] == "new_context"
    assert "prompt body 6" in head_clears[-1]["data"]["initialMessage"]
    # Ephemeral and child clears were excluded from header markers.
    assert "clear-ephemeral" not in [ev.get("id") for ev in head_events]
    assert "clear-child" not in [ev.get("id") for ev in head_events]

    head_compactions = [ev for ev in head_events if is_durable_root_compaction_complete(ev)]
    assert [ev["id"] for ev in head_compactions] == compaction_ids
    for comp in head_compactions:
        assert comp["data"]["success"] is True
        assert comp["data"]["outcome"] == "applied"
        assert comp["data"]["preCompactionTokens"] == 120_000
        assert "summaryContent" not in comp["data"]

    assert count_head_window_events(sdir / "events.jsonl") == (6, 3)
    assert "".join(journal_chain.iter_session_history(sdir)).encode("utf-8") == original_bytes


def test_chunk_post_clear_compaction_boundary_preserves_car_witnesses(tmp_path: Path) -> None:
    state = tmp_path / "session-state"

    # Case A: human-directed user message between last clear and compaction satisfies both invariants.
    sid_a = "sess-witness-human"
    asset_id = "witness-asset-1"
    lines_a: list[bytes] = [
        _ev("session.start", {"sessionId": sid_a, "version": 1, "producer": "copilot-agent"}),
        _ev("session.binary_asset", {"assetId": asset_id, "mimeType": "image/png", "data": "AA=="}),
        _ev("user.message", {"content": "window 0 filler " + ("a" * 500)}),
        _ev(
            "session.context_cleared",
            {"reason": "new_context", "initialMessage": "Continue after rollover"},
            event_id="clear-a-1",
        ),
        _ev(
            "user.message",
            {
                "content": "human turn with attachment",
                "attachments": [{"type": "blob", "assetId": asset_id}],
            },
            event_id="human-witness",
        ),
        _ev(
            "session.compaction_complete",
            {"success": True, "outcome": "applied", "summaryContent": "compacted"},
            event_id="comp-a-1",
        ),
        _ev("assistant.message", {"content": "post-compaction assistant only"}),
    ]
    sdir_a = _make_session(state, sid_a, lines_a)
    res_a = chunk_session(
        sdir_a, threshold_bytes=400, max_chunk_bytes=2000, min_idle_seconds=0.0, backup_root=None
    )
    assert res_a.status == "chunked" and res_a.verified_conservation
    assert res_a.boundary_type == "session.compaction_complete"
    head_a = [json.loads(ln) for ln in (sdir_a / "events.jsonl").read_bytes().splitlines()[1:]]
    ids_a = [ev.get("id") for ev in head_a]
    assert ids_a.index("clear-a-1") < ids_a.index("human-witness") < ids_a.index("comp-a-1")
    # Latest clear before compaction keeps initialMessage and witness binary asset is anchored.
    clear_a = next(ev for ev in head_a if ev.get("id") == "clear-a-1")
    assert clear_a["data"]["initialMessage"] == "Continue after rollover"
    assert any(
        ev["type"] == "session.binary_asset" and ev["data"]["assetId"] == asset_id for ev in head_a
    )

    # Case B: autopilot user.message (hint witness) + non-bookkeeping tool pair (progress witness),
    # ignoring memory/recovery-pending messages and bookkeeping tools.
    sid_b = "sess-witness-tool"
    lines_b: list[bytes] = [
        _ev("session.start", {"sessionId": sid_b, "version": 1, "producer": "copilot-agent"}),
        _ev("user.message", {"content": "old filler " + ("b" * 500)}),
        _ev(
            "session.context_cleared",
            {"reason": "new_context", "initialMessage": "Resume task"},
            event_id="clear-b-1",
        ),
        _ev("user.message", {"content": "mem", "source": "memory"}, event_id="msg-memory"),
        _ev(
            "user.message",
            {"content": "pending", "__copilotContextRecoveryPending": True},
            event_id="msg-pending",
        ),
        _ev(
            "user.message",
            {"content": "autopilot step", "isAutopilotContinuation": True},
            event_id="msg-autopilot",
        ),
        _ev(
            "tool.execution_start",
            {"toolCallId": "tc-book", "toolName": "session_artifacts"},
            event_id="book-start",
        ),
        _ev(
            "tool.execution_complete",
            {"toolCallId": "tc-book", "success": True},
            event_id="book-done",
        ),
        _ev(
            "tool.execution_start",
            {"toolCallId": "tc-real", "toolName": "bash"},
            event_id="real-start",
        ),
        _ev(
            "tool.execution_complete",
            {"toolCallId": "tc-real", "success": True},
            event_id="real-done",
        ),
        _ev(
            "session.compaction_complete",
            {"success": True, "outcome": "applied", "summaryContent": "compacted"},
            event_id="comp-b-1",
        ),
        _ev("assistant.message", {"content": "assistant only after compaction"}),
    ]
    sdir_b = _make_session(state, sid_b, lines_b)
    res_b = chunk_session(
        sdir_b, threshold_bytes=400, max_chunk_bytes=2000, min_idle_seconds=0.0, backup_root=None
    )
    assert res_b.status == "chunked" and res_b.verified_conservation
    head_b_ids = [
        json.loads(ln).get("id") for ln in (sdir_b / "events.jsonl").read_bytes().splitlines()[1:]
    ]
    assert "msg-memory" not in head_b_ids
    assert "msg-pending" not in head_b_ids
    assert "book-start" not in head_b_ids
    assert "book-done" not in head_b_ids
    assert (
        head_b_ids.index("clear-b-1")
        < head_b_ids.index("msg-autopilot")
        < head_b_ids.index("real-start")
        < head_b_ids.index("real-done")
        < head_b_ids.index("comp-b-1")
    )

    # Case C: active tail already has a human-directed user.message -> no pre-compaction witness added.
    sid_c = "sess-witness-tail-present"
    lines_c: list[bytes] = [
        _ev("session.start", {"sessionId": sid_c, "version": 1, "producer": "copilot-agent"}),
        _ev("user.message", {"content": "old filler " + ("c" * 500)}),
        _ev(
            "session.context_cleared",
            {"reason": "new_context", "initialMessage": "Resume task"},
            event_id="clear-c-1",
        ),
        _ev("user.message", {"content": "pre-compaction human"}, event_id="pre-human"),
        _ev(
            "session.compaction_complete",
            {"success": True, "outcome": "applied", "summaryContent": "compacted"},
            event_id="comp-c-1",
        ),
        _ev("user.message", {"content": "post-compaction human"}, event_id="post-human"),
    ]
    sdir_c = _make_session(state, sid_c, lines_c)
    res_c = chunk_session(
        sdir_c, threshold_bytes=400, max_chunk_bytes=2000, min_idle_seconds=0.0, backup_root=None
    )
    assert res_c.status == "chunked" and res_c.verified_conservation
    head_c_ids = [
        json.loads(ln).get("id") for ln in (sdir_c / "events.jsonl").read_bytes().splitlines()[1:]
    ]
    assert "clear-c-1" in head_c_ids
    assert "pre-human" not in head_c_ids
    assert "post-human" in head_c_ids


def test_incremental_rechunk_preserves_cumulative_window_ordinals(tmp_path: Path) -> None:
    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-inc-windows"
    lines: list[bytes] = [
        _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"}),
    ]
    for w in range(1, 5):
        lines.append(_ev("user.message", {"content": f"w{w} " + ("x" * 250)}))
        lines.append(_ev("session.context_cleared", {"reason": "new_context"}, event_id=f"c-{w}"))
    lines.append(_ev("user.message", {"content": "tail 4"}))
    sdir = _make_session(state, sid, lines)

    r1 = chunk_session(
        sdir, threshold_bytes=400, max_chunk_bytes=2000, min_idle_seconds=0.0, backup_root=backups
    )
    assert r1.status == "chunked" and r1.verified_conservation
    assert count_head_window_events(sdir / "events.jsonl") == (4, 0)

    # Append 3 more context clears + 1 compaction and update recovery checkpoint to window 7.
    appended: list[bytes] = []
    for w in range(5, 8):
        appended.append(_ev("user.message", {"content": f"w{w} " + ("y" * 250)}))
        if w == 6:
            appended.append(
                _ev(
                    "session.compaction_complete",
                    {"success": True, "outcome": "applied", "summaryContent": "s6"},
                    event_id="comp-6",
                )
            )
        appended.append(
            _ev("session.context_cleared", {"reason": "new_context"}, event_id=f"c-{w}")
        )
    appended.append(_ev("user.message", {"content": "tail 7"}))
    with open(sdir / "events.jsonl", "ab") as fh:
        fh.writelines(appended)
    _write_recovery_checkpoint(
        sdir,
        sid,
        {"agent_session_id": sid, "writer_window": 7, "binding": {"source_window": 6}},
    )

    r2 = chunk_session(
        sdir, threshold_bytes=100, max_chunk_bytes=2000, min_idle_seconds=0.0, backup_root=backups
    )
    assert r2.status == "chunked" and r2.verified_conservation
    assert count_head_window_events(sdir / "events.jsonl") == (7, 1)
    head_clear_ids = [
        ev["id"]
        for ev in (
            json.loads(ln) for ln in (sdir / "events.jsonl").read_bytes().splitlines()[1:]
        )
        if is_durable_root_context_cleared(ev)
    ]
    assert head_clear_ids == [f"c-{w}" for w in range(1, 8)]
    assert "".join(journal_chain.iter_session_history(sdir)).encode("utf-8") == (
        b"".join(lines) + b"".join(appended)
    )


def test_chunk_fails_closed_against_incompatible_or_unsafe_recovery_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_logger.sync import events_chunk_recovery

    state = tmp_path / "session-state"
    backups = tmp_path / "backups"
    sid = "sess-future-window"
    raw_lines, _ = _sample_history(sid, filler_count=8)
    original_bytes = b"".join(raw_lines)
    sdir = _make_session(state, sid, raw_lines)

    # 1. writer_window (5) > head durable clears (1) -> fails closed before backup/mutation.
    cp_path = _write_recovery_checkpoint(
        sdir, sid, {"agent_session_id": sid, "writer_window": 5}
    )
    res_w = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=2500, min_idle_seconds=0.0, backup_root=backups
    )
    assert res_w.status == "failed"
    assert "below recovery checkpoint required window (5)" in res_w.reason
    assert (sdir / "events.jsonl").read_bytes() == original_bytes
    assert list(sdir.glob("events.*.jsonl")) == []
    assert not (backups / sid).exists()

    # 2. binding.source_window (4) > head clears (1) even when writer_window <= 1.
    cp_path.write_text(
        json.dumps(
            {"agent_session_id": sid, "writer_window": 1, "binding": {"source_window": 4}}
        ),
        encoding="utf-8",
    )
    res_b = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=2500, min_idle_seconds=0.0, backup_root=backups
    )
    assert res_b.status == "failed"
    assert "required window (4)" in res_b.reason

    # 3. Malformed checkpoint.json fails closed.
    cp_path.write_text("{not-json", encoding="utf-8")
    res_bad = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=2500, min_idle_seconds=0.0, backup_root=backups
    )
    assert res_bad.status == "failed"
    assert "invalid JSON" in res_bad.reason

    # 4. Symlink / reparse point checkpoint.json fails closed.
    cp_path.write_text(
        json.dumps({"agent_session_id": sid, "writer_window": 1}), encoding="utf-8"
    )
    monkeypatch.setattr(
        events_chunk_recovery, "is_link_or_reparse", lambda p, m: p == cp_path
    )
    res_sym = chunk_session(
        sdir, threshold_bytes=500, max_chunk_bytes=2500, min_idle_seconds=0.0, backup_root=backups
    )
    assert res_sym.status == "failed"
    assert "not a plain file" in res_sym.reason


def test_repair_recovers_missing_markers_and_witness_preserving_post_chunk_bytes_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    copilot_dir = tmp_path / "copilot"
    state = copilot_dir / "session-state"
    home = tmp_path / "logger-home"
    home.mkdir()
    sid = "sess-repair-1"
    sdir = state / sid
    sdir.mkdir(parents=True)

    # Construct a legacy chunked session (events.1.jsonl + events.2.jsonl + head events.jsonl)
    # where the old chunker dropped 5 prior durable root context_cleared events, 1 prior
    # compaction_complete, and the post-clear witness before compaction_2, AND the resumed
    # session already appended post-chunk turns that must survive byte-for-byte.
    start_line = _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"})
    model_line = _ev("session.model_change", {"newModel": "gpt-test", "source": "sdk"})
    seg1_orig = [
        start_line,
        model_line,
        _ev("user.message", {"content": "turn 0"}),
        _ev(
            "session.context_cleared",
            {"reason": "new_context", "initialMessage": "huge old prompt 1 " + ("A" * 400)},
            event_id="clr-1",
        ),
        _ev("user.message", {"content": "turn 1"}),
        _ev(
            "session.compaction_complete",
            {"success": True, "outcome": "applied", "summaryContent": "huge old summary " + ("B" * 400)},
            event_id="cmp-1",
        ),
        _ev("session.context_cleared", {"reason": "new_context"}, event_id="clr-2"),
        _ev("session.context_cleared", {"reason": "new_context"}, event_id="clr-3"),
    ]
    seg1_bytes = b"".join(seg1_orig)
    (sdir / "events.1.jsonl").write_bytes(seg1_bytes)

    seg2_link = make_journal_link_line(sid, "events.1.jsonl", "clr-3")
    seg2_cp_start = mark_checkpoint(start_line)
    comp2_line = _ev(
        "session.compaction_complete",
        {"success": True, "outcome": "applied", "summaryContent": "active summary"},
        event_id="cmp-2",
    )
    tail_assist_line = _ev("assistant.message", {"content": "active tail reply"}, event_id="asst-tail")
    seg2_orig = [
        _ev("session.context_cleared", {"reason": "new_context"}, event_id="clr-4"),
        _ev("user.message", {"content": "turn 4"}),
        _ev(
            "session.context_cleared",
            {"reason": "new_context", "initialMessage": "Keep rollover prompt"},
            event_id="clr-5",
        ),
        _ev("user.message", {"content": "post-clear human witness"}, event_id="witness-human"),
        comp2_line,
        tail_assist_line,
    ]
    (sdir / "events.2.jsonl").write_bytes(seg2_link + seg2_cp_start + b"".join(seg2_orig))

    # Post-chunk turns appended verbatim after resume (deliberately non-canonical spacing + unicode).
    post_chunk_raw = (
        b'{"id": "post-1", "timestamp": "2026-01-02T00:00:00.000Z", "parentId": "asst-tail", '
        b'"type": "session.resume", "data": {"resumeTime": "2026-01-02T00:00:00.000Z"}}\n'
        b'{"id": "post-2", "timestamp": "2026-01-02T00:00:01.000Z", "parentId": "post-1", '
        b'"type": "user.message", "data": {"content": "after resume \xc3\xa9\xf0\x9f\x9a\x80", '
        b'"source": "memory"}}\n'
        b'{"id": "post-3", "timestamp": "2026-01-02T00:00:02.000Z", "parentId": "post-2", '
        b'"type": "assistant.message", "data": {"content": "preserved verbatim"}}\n'
    )
    head_link = make_journal_link_line(sid, "events.2.jsonl", "asst-tail")
    broken_head = (
        head_link
        + mark_checkpoint(start_line)
        + mark_checkpoint(model_line)
        + mark_checkpoint(comp2_line)
        + mark_checkpoint(tail_assist_line)
        + post_chunk_raw
    )
    events_path = sdir / "events.jsonl"
    events_path.write_bytes(broken_head)
    old_ts = time.time() - 3600.0
    os.utime(events_path, (old_ts, old_ts))
    _write_recovery_checkpoint(
        sdir,
        sid,
        {"agent_session_id": sid, "writer_window": 4, "binding": {"source_window": 5}},
    )
    expected_full_history = seg1_bytes + b"".join(seg2_orig) + post_chunk_raw
    assert "".join(journal_chain.iter_session_history(sdir)).encode("utf-8") == expected_full_history

    cfg = Config(data={"sync": {"source": str(copilot_dir)}}, home=home)
    monkeypatch.setattr(engine, "load_config", lambda **_kw: cfg)

    # 1. Dry-run reports exact missing counts without mutating or creating backups.
    rc = engine.main(
        [
            "chunk-events",
            "--repair",
            "--session",
            sid,
            "--session-state-dir",
            str(state),
            "--min-idle-seconds",
            "60",
            "--json",
        ]
    )
    assert rc == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["dry_run"] is True
    assert dry_payload["candidates"] == 1
    assert dry_payload["repaired"] == 0
    dry_res = dry_payload["results"][0]
    assert dry_res["status"] == "dry-run"
    assert dry_res["missing_clears"] == 5
    assert dry_res["missing_compactions"] == 1
    assert dry_res["missing_witnesses"] == 1
    assert dry_res["head_clears_before"] == 0
    assert dry_res["head_clears_after"] == 5
    assert events_path.read_bytes() == broken_head
    assert not (home / "events-backups").exists()

    # 2. Live/locked session is strictly refused.
    lock_file = sdir / f"inuse.{os.getpid()}.lock"
    lock_file.write_text("", encoding="utf-8")
    locked = repair_session_head(
        sdir, min_idle_seconds=60.0, backup_root=home / "events-backups", dry_run=False
    )
    lock_file.unlink()
    assert locked.status == "skipped"
    assert f"owner-alive:{os.getpid()}" in locked.reason
    assert events_path.read_bytes() == broken_head

    # 3. --repair --apply repairs head, creates verified backup, preserves post-chunk bytes verbatim.
    rc = engine.main(
        [
            "chunk-events",
            "--repair",
            "--apply",
            "--session",
            sid,
            "--session-state-dir",
            str(state),
            "--min-idle-seconds",
            "60",
            "--json",
        ]
    )
    assert rc == 0
    apply_payload = json.loads(capsys.readouterr().out)
    assert apply_payload["repaired"] == 1
    rep = apply_payload["results"][0]
    assert rep["status"] == "repaired"
    assert rep["verified_conservation"] is True
    assert rep["verified_recovery_parity"] is True
    assert rep["head_clears_after"] == 5
    assert rep["post_chunk_bytes_preserved"] == len(post_chunk_raw)
    assert rep["backup"] is not None
    backup_zip = Path(rep["backup"]["path"])
    assert backup_zip.is_file()
    with zipfile.ZipFile(backup_zip, "r") as zf:
        assert zf.testzip() is None
        assert zf.read("events.jsonl") == broken_head

    repaired_bytes = events_path.read_bytes()
    assert repaired_bytes.endswith(post_chunk_raw)
    repaired_lines = repaired_bytes.splitlines()
    assert json.loads(repaired_lines[0])["type"] == "session.journal_link"
    assert json.loads(repaired_lines[1])["type"] == "session.start"
    prefix_ev = [
        json.loads(ln) for ln in repaired_lines[1 : len(repaired_lines) - 3]
    ]
    assert all(ev.get("checkpoint") is True for ev in prefix_ev)
    prefix_ids = [ev.get("id") for ev in prefix_ev]
    assert [ev["id"] for ev in prefix_ev if is_durable_root_context_cleared(ev)] == [
        "clr-1",
        "clr-2",
        "clr-3",
        "clr-4",
        "clr-5",
    ]
    assert [ev["id"] for ev in prefix_ev if is_durable_root_compaction_complete(ev)] == [
        "cmp-1",
        "cmp-2",
    ]
    assert prefix_ids.index("clr-1") < prefix_ids.index("cmp-1") < prefix_ids.index("clr-2")
    assert prefix_ids.index("clr-5") < prefix_ids.index("witness-human") < prefix_ids.index("cmp-2")
    # Superseded clear/compaction stripped heavy bodies; clr-5 retains initialMessage.
    clr1 = next(ev for ev in prefix_ev if ev.get("id") == "clr-1")
    clr5 = next(ev for ev in prefix_ev if ev.get("id") == "clr-5")
    cmp1 = next(ev for ev in prefix_ev if ev.get("id") == "cmp-1")
    assert "initialMessage" not in clr1["data"]
    assert clr5["data"]["initialMessage"] == "Keep rollover prompt"
    assert "summaryContent" not in cmp1["data"]
    assert "".join(journal_chain.iter_session_history(sdir)).encode("utf-8") == expected_full_history

    # 4. Re-running --repair --apply is strictly idempotent (zero mutation, no extra backup).
    os.utime(events_path, (old_ts, old_ts))
    backups_before = sorted((home / "events-backups" / sid).glob("events-*.zip"))
    rc = engine.main(
        [
            "chunk-events",
            "--repair",
            "--apply",
            "--session-state-dir",
            str(state),
            "--min-idle-seconds",
            "60",
            "--json",
        ]
    )
    assert rc == 0
    idem_payload = json.loads(capsys.readouterr().out)
    assert idem_payload["repaired"] == 0
    assert idem_payload["skipped_compatible"] == 1
    assert idem_payload["results"][0]["status"] == "skipped"
    assert idem_payload["results"][0]["reason"] == "already-compatible"
    assert events_path.read_bytes() == repaired_bytes
    assert sorted((home / "events-backups" / sid).glob("events-*.zip")) == backups_before

    # 5. Combining --restore and --repair is rejected cleanly.
    rc_bad = engine.main(
        ["chunk-events", "--repair", "--restore", str(backup_zip), "--session", sid]
    )
    assert rc_bad == 2
    _ = capsys.readouterr()

    # 6. Repair fails closed if recovery checkpoint requires an unreachable window.
    _write_recovery_checkpoint(sdir, sid, {"agent_session_id": sid, "writer_window": 99})
    fail_summary = repair_chunked_sessions(
        state, min_idle_seconds=0.0, backup_root=home / "events-backups", dry_run=False
    )
    assert fail_summary.repaired == 0
    assert len(fail_summary.failed) == 1
    assert "99" in fail_summary.failed[0]
    assert events_path.read_bytes() == repaired_bytes


def test_failed_tool_completions_do_not_saturate_post_clear_witness_tracking(
    tmp_path: Path,
) -> None:
    state = tmp_path / "session-state"
    sid = "sess-failed-tools-saturation"
    lines: list[bytes] = [
        _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"}),
        _ev(
            "session.context_cleared",
            {"reason": "new_context", "initialMessage": "Resume after clear"},
            event_id="clear-sat-1",
        ),
        _ev(
            "user.message",
            {"content": "autopilot continuation", "isAutopilotContinuation": True},
            event_id="auto-sat-1",
        ),
    ]
    # Emit >256 failed non-bookkeeping tool calls; their completions must evict
    # their starts so the bounded open-tool maps never saturate.
    for i in range(270):
        cid = f"fail-call-{i}"
        lines.append(
            _ev(
                "tool.execution_start",
                {"toolCallId": cid, "toolName": "bash"},
                event_id=f"fail-start-{i}",
            )
        )
        lines.append(
            _ev(
                "tool.execution_complete",
                {"toolCallId": cid, "success": False},
                event_id=f"fail-done-{i}",
            )
        )
    # 271st tool call succeeds and must still be captured as the rollover progress witness.
    lines.append(
        _ev(
            "tool.execution_start",
            {"toolCallId": "ok-call-271", "toolName": "bash"},
            event_id="ok-start-271",
        )
    )
    lines.append(
        _ev(
            "tool.execution_complete",
            {"toolCallId": "ok-call-271", "success": True},
            event_id="ok-done-271",
        )
    )
    lines.append(
        _ev(
            "session.compaction_complete",
            {"success": True, "outcome": "applied", "summaryContent": "compacted"},
            event_id="comp-sat-1",
        )
    )
    lines.append(_ev("assistant.message", {"content": "post-compaction reply"}))

    sdir = _make_session(state, sid, lines)
    res = chunk_session(
        sdir,
        threshold_bytes=500,
        max_chunk_bytes=200_000,
        min_idle_seconds=0.0,
        backup_root=None,
    )
    assert res.status == "chunked" and res.verified_conservation
    head_ids = [
        json.loads(ln).get("id") for ln in (sdir / "events.jsonl").read_bytes().splitlines()[1:]
    ]
    assert (
        head_ids.index("clear-sat-1")
        < head_ids.index("auto-sat-1")
        < head_ids.index("ok-start-271")
        < head_ids.index("ok-done-271")
        < head_ids.index("comp-sat-1")
    )
    assert "fail-start-0" not in head_ids
    assert "fail-done-0" not in head_ids


def test_straddling_tool_start_preserved_when_completion_survives_compaction(
    tmp_path: Path,
) -> None:
    state = tmp_path / "session-state"
    sid = "sess-straddling-tool"
    asset_id = "straddle-asset-1"
    start_ev = _ev("session.start", {"sessionId": sid, "version": 1, "producer": "copilot-agent"})
    asset_ev = _ev(
        "session.binary_asset",
        {"assetId": asset_id, "mimeType": "image/png", "data": "AA=="},
        event_id="asset-def-1",
    )
    clear_ev = _ev(
        "session.context_cleared",
        {"reason": "new_context", "initialMessage": "Continue across compaction"},
        event_id="clear-strad-1",
    )
    auto_ev = _ev(
        "user.message",
        {"content": "autopilot step", "isAutopilotContinuation": True},
        event_id="auto-strad-1",
    )
    tool_start_ev = _ev(
        "tool.execution_start",
        {"toolCallId": "tc-straddle", "toolName": "bash", "assetId": asset_id},
        event_id="strad-start",
    )
    comp_ev = _ev(
        "session.compaction_complete",
        {"success": True, "outcome": "applied", "summaryContent": "compacted"},
        event_id="comp-strad-1",
    )
    tool_done_ev = _ev(
        "tool.execution_complete",
        {"toolCallId": "tc-straddle", "success": True},
        event_id="strad-done",
    )
    lines: list[bytes] = [
        start_ev,
        asset_ev,
        _ev("user.message", {"content": "old filler " + ("f" * 500)}),
        clear_ev,
        auto_ev,
        tool_start_ev,
        comp_ev,
        tool_done_ev,
        _ev("assistant.message", {"content": "finished after compaction"}),
    ]
    sdir = _make_session(state, sid, lines)

    res = chunk_session(
        sdir, threshold_bytes=400, max_chunk_bytes=2000, min_idle_seconds=0.0, backup_root=None
    )
    assert res.status == "chunked" and res.verified_conservation
    head_events = [json.loads(ln) for ln in (sdir / "events.jsonl").read_bytes().splitlines()[1:]]
    head_ids = [ev.get("id") for ev in head_events]
    assert (
        head_ids.index("asset-def-1")
        < head_ids.index("clear-strad-1")
        < head_ids.index("auto-strad-1")
        < head_ids.index("strad-start")
        < head_ids.index("comp-strad-1")
        < head_ids.index("strad-done")
    )
    assert head_ids.count("strad-done") == 1

    # Also verify offline repair recovers the missing straddling start without duplicating
    # the surviving completion, and that a second repair run is idempotent.
    sid_rep = "sess-straddling-repair"
    sdir_rep = state / sid_rep
    sdir_rep.mkdir(parents=True)
    (sdir_rep / "events.1.jsonl").write_bytes(b"".join(lines))
    broken_head = (
        make_journal_link_line(sid_rep, "events.1.jsonl", "strad-done")
        + mark_checkpoint(start_ev)
        + mark_checkpoint(comp_ev)
        + mark_checkpoint(tool_done_ev)
    )
    ep = sdir_rep / "events.jsonl"
    ep.write_bytes(broken_head)
    rep1 = repair_session_head(sdir_rep, min_idle_seconds=0.0, backup_root=None, dry_run=False)
    assert rep1.status == "repaired" and rep1.verified_conservation
    rep_ids = [json.loads(ln).get("id") for ln in ep.read_bytes().splitlines()[1:]]
    assert (
        rep_ids.index("asset-def-1")
        < rep_ids.index("clear-strad-1")
        < rep_ids.index("auto-strad-1")
        < rep_ids.index("strad-start")
        < rep_ids.index("comp-strad-1")
        < rep_ids.index("strad-done")
    )
    assert rep_ids.count("strad-done") == 1

    rep2 = repair_session_head(sdir_rep, min_idle_seconds=0.0, backup_root=None, dry_run=False)
    assert rep2.status == "skipped" and rep2.reason == "already-compatible"



