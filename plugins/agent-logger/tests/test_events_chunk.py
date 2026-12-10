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
    restore_events_backup,
)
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


def test_cli_refuses_essential_sync_and_default_sync_preserves_chunked_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agent_logger.sync.targets.filesystem import LocalTarget

    copilot_dir = tmp_path / "copilot"
    state = copilot_dir / "session-state"
    home = tmp_path / "logger-home"
    home.mkdir()
    sync_dest = tmp_path / "sync-dest"
    sid = "sess-sync-roundtrip"
    raw_lines, _ = _sample_history(sid, filler_count=10)
    original_bytes = b"".join(raw_lines)
    sdir = _make_session(state, sid, raw_lines)

    # 1. sync.session_files=essential must refuse chunk-events without mutating session
    essential_cfg = Config(
        data={"sync": {"source": str(copilot_dir), "session_files": "essential"}},
        home=home,
    )
    monkeypatch.setattr(engine, "load_config", lambda **_kw: essential_cfg)
    rc = engine.main(
        ["chunk-events", "--apply", "--threshold-mb", "0.001", "--max-chunk-mb", "0.002", "--json"]
    )
    assert rc == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert "essential" in err_payload["error"]
    assert (sdir / "events.jsonl").read_bytes() == original_bytes

    # 2. Normal sync (session_files=all): chunk -> push -> iter_session_history preserves 100%
    normal_cfg = Config(
        data={"sync": {"source": str(copilot_dir), "target": "local", "local_path": str(sync_dest)}},
        home=home,
    )
    monkeypatch.setattr(engine, "load_config", lambda **_kw: normal_cfg)
    rc_ok = engine.main(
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
    assert rc_ok == 0
    _ = capsys.readouterr()

    target = LocalTarget({"path": str(sync_dest)})
    push_res = target.push(copilot_dir, "test-machine")
    assert push_res.ok
    synced_session = sync_dest / "test-machine" / "session-state" / sid
    reconstructed = "".join(journal_chain.iter_session_history(synced_session)).encode("utf-8")
    assert reconstructed == original_bytes
