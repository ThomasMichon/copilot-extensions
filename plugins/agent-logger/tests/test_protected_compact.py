"""Tests for cold ZIP/tar.gz archival under ``sync.session_files: essential``.

Covers end-to-end ``sync.compact`` (``zip`` and ``targz`` codecs),
``compact-hub``, optional ``sync.redact_secrets: true``, uncompressed sidecars,
fail-closed reclamation and accounting gates, ``retention_days: infinite``
separation, and transparent readback via ``sessions.open_events_stream()`` and
``agent_logger.analytics.analyze_session()``.
"""

from __future__ import annotations

import copy
import json
import os
import tarfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from agent_logger import secret_patterns, sessions
from agent_logger.analytics import analyze_session
from agent_logger.config import Config, load_config
from agent_logger.sync import compact as compact_mod
from agent_logger.sync import engine, protected_archive, protection
from agent_logger.sync.targets.filesystem import LocalTarget

MARKER = secret_patterns.REDACTION_MARKER
NOW = datetime.now(timezone.utc)


def _gh() -> str:
    return "gh" + "p_" + "B" * 36


def _bearer() -> str:
    return "Bear" + "er " + "y" * 24


def _aws() -> str:
    return "AK" + "IA" + "ZYXWVUTSRQPONMLK"


def _has_secret(data: bytes | str) -> bool:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return any(s.encode("utf-8") in raw for s in (_gh(), _bearer(), _aws()))


@pytest.fixture(autouse=True)
def _fixed_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "_machine", lambda _cfg: "box")


def _usage_evidence(sid: str, *, input_tokens: int = 7500) -> bytes:
    payload = {
        "schema": "agent-logger.usage-evidence",
        "version": 1,
        "session_id": sid,
        "records": [
            {
                "source": "session-store",
                "multiplicity": 2,
                "values": {
                    "model": "model-alpha",
                    "input_tokens": input_tokens,
                    "output_tokens": 400,
                    "cache_read_tokens": 1000,
                    "cache_write_tokens": 200,
                    "duration": 1200,
                },
            }
        ],
    }
    return (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")


def _write_rotated_session(
    state_root: Path,
    sid: str,
    *,
    updated: datetime,
    cwd: str,
    include_secrets: bool = True,
    evidence_only: bool = False,
) -> Path:
    sess = state_root / sid
    (sess / "checkpoints").mkdir(parents=True)
    (sess / "files").mkdir(parents=True)
    (sess / "rewind-file-snapshots").mkdir(parents=True)

    sec1 = " tok=" + _gh() if include_secrets else ""
    sec2 = " auth=" + _bearer() if include_secrets else ""

    if evidence_only:
        head_events: list[dict[str, Any]] = [
            {
                "type": "session.start",
                "timestamp": "2026-02-01T10:00:00Z",
                "data": {"sessionId": sid, "startTime": "2026-02-01T10:00:00Z"},
            },
            {
                "type": "user.message",
                "timestamp": "2026-02-01T10:00:05Z",
                "data": {"content": "Evidence-only turn" + sec1},
            },
        ]
        (sess / "events.jsonl").write_bytes(
            "".join(json.dumps(r) + "\n" for r in head_events).encode("utf-8")
        )
    else:
        seg1_events: list[dict[str, Any]] = [
            {
                "type": "session.start",
                "timestamp": "2026-02-01T10:00:00Z",
                "data": {"sessionId": sid, "startTime": "2026-02-01T10:00:00Z"},
            },
            {
                "type": "user.message",
                "timestamp": "2026-02-01T10:00:05Z",
                "data": {"content": "Pre-rotation turn" + sec1},
            },
            {
                "type": "session.usage_record",
                "timestamp": "2026-02-01T10:00:10Z",
                "id": "u-1",
                "data": {
                    "usage": {
                        "apiCallId": "api-1",
                        "model": "model-alpha",
                        "inputTokens": 1500,
                        "outputTokens": 200,
                        "duration": 600,
                    }
                },
            },
        ]
        replay = {**seg1_events[-1], "checkpoint": True}
        head_events = [
            {
                "type": "session.journal_link",
                "data": {"version": 1, "previousFile": "events.1.jsonl", "sessionId": sid},
            },
            replay,
            {
                "type": "user.message",
                "timestamp": "2026-02-01T10:05:00Z",
                "data": {"content": "Post-rotation turn" + sec2},
            },
            {
                "type": "session.usage_record",
                "timestamp": "2026-02-01T10:05:05Z",
                "id": "u-2",
                "data": {
                    "usage": {
                        "apiCallId": "api-2",
                        "model": "model-alpha",
                        "inputTokens": 2500,
                        "outputTokens": 300,
                        "duration": 800,
                    }
                },
            },
        ]
        (sess / "events.1.jsonl").write_bytes(
            "".join(json.dumps(r) + "\n" for r in seg1_events).encode("utf-8")
        )
        (sess / "events.jsonl").write_bytes(
            "".join(json.dumps(r) + "\n" for r in head_events).encode("utf-8")
        )

    ws_note = f" summary: work {_aws()}" if include_secrets else " summary: work"
    (sess / "workspace.yaml").write_text(
        f"id: {sid}\ncwd: {cwd}\nupdated_at: {updated.isoformat()}\n{ws_note.strip()}\n",
        encoding="utf-8",
    )
    (sess / "origin.json").write_text(
        json.dumps({"machine": "box", "note": _gh() if include_secrets else "clean"}),
        encoding="utf-8",
    )
    (sess / "review-annotations.json").write_text(
        json.dumps(
            [{"repo": "acme/demo", "pr_number": 42, "role": "reviewer", "recorded_at": "2026-02-01T10:00:00Z"}]
        ),
        encoding="utf-8",
    )
    (sess / "context.json").write_text(
        json.dumps({"cwd": cwd, "token": _gh() if include_secrets else "none"}),
        encoding="utf-8",
    )
    (sess / "checkpoints" / "index.md").write_text(
        "# checkpoints\n" + (_gh() if include_secrets else "ok") + "\n",
        encoding="utf-8",
    )
    (sess / "usage-evidence.json").write_bytes(_usage_evidence(sid, input_tokens=7500))

    # Non-essential and non-canonical files that MUST NOT enter an essential archive.
    (sess / "files" / "bulky.txt").write_text("non-essential " + _gh() + "\n", encoding="utf-8")
    (sess / "files" / "events.1.jsonl").write_text('{"nested": true}\n', encoding="utf-8")
    (sess / "rewind-file-snapshots" / "snap.json").write_text('{"snap": 1}\n', encoding="utf-8")
    (sess / "checkpoints" / "001-extra.md").write_text("extra\n", encoding="utf-8")
    (sess / "session.db").write_bytes(b"SQLite format 3\x00" + b"\x00" * 32)
    (sess / "events.0.jsonl").write_text('{"noncanonical": 0}\n', encoding="utf-8")
    (sess / "events.01.jsonl").write_text('{"noncanonical": 1}\n', encoding="utf-8")
    return sess


def _make_cfg(
    tmp_path: Path,
    *,
    codec: str = "zip",
    redact: bool = False,
    files: str = "essential",
    target: str = "local",
    compact_enabled: bool = True,
    retention_days: Any = "infinite",
    usage_capture: bool = False,
) -> tuple[Config, Path, Path]:
    home = tmp_path / "home"
    src = tmp_path / "copilot"
    dest = tmp_path / "dest"
    data = copy.deepcopy(load_config(home=home, include_repo=False).as_dict())
    sync = data["sync"]
    sync["source"] = str(src)
    sync["target"] = target
    sync["targets"]["local"]["path"] = str(dest)
    sync["session_files"] = files
    sync["redact_secrets"] = redact
    sync["retention_days"] = retention_days
    sync["usage_capture"] = usage_capture
    sync["compact"] = {
        "enabled": compact_enabled,
        "codec": codec,
        "min_age_days": 30,
        "require_untracked_worktree": True,
        "archive_root": str(tmp_path / "archived-sessions"),
    }
    return Config(data, home), src, dest


def _archive_members(archive: Path) -> set[str]:
    return set(sessions.codec_for_archive(archive).list_members(archive))


def _all_archive_bytes(archive: Path) -> bytes:
    codec = sessions.codec_for_archive(archive)
    chunks: list[bytes] = []
    for name in codec.list_members(archive):
        data = codec.read_member(archive, name)
        if data is not None:
            chunks.append(data)
    return b"\n".join(chunks)


# --- End-to-end essential + compact (zip & targz, with & without redaction) ---


@pytest.mark.parametrize("codec", ["zip", "targz"])
@pytest.mark.parametrize("redact", [False, True])
def test_essential_compact_end_to_end_and_readback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    codec: str,
    redact: bool,
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec=codec, redact=redact)
    state = src / "session-state"
    tracked_wt = tmp_path / "active-wt"
    tracked_wt.mkdir()
    tracked_norm = os.path.normcase(os.path.normpath(str(tracked_wt)))
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: {tracked_norm})

    old_rot = _write_rotated_session(
        state, "cold-rot", updated=NOW - timedelta(days=45), cwd="C:/repo/pruned-1",
    )
    old_ev = _write_rotated_session(
        state,
        "cold-ev",
        updated=NOW - timedelta(days=45),
        cwd="C:/repo/pruned-2",
        evidence_only=True,
    )
    recent = _write_rotated_session(
        state, "recent-1", updated=NOW - timedelta(days=5), cwd="C:/repo/pruned-3",
    )
    active = _write_rotated_session(
        state, "tracked-1", updated=NOW - timedelta(days=45), cwd=str(tracked_wt),
    )

    code = engine.run_sync(cfg, prune=True, verbose=True)
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert "compaction skipped" not in captured.out
    assert "compacted 2 local session(s)" in captured.out

    # Local cold untracked dirs reclaimed; recent and tracked kept live.
    assert not old_rot.exists()
    assert not old_ev.exists()
    assert recent.is_dir()
    assert active.is_dir()

    hub_archived = dest / "box" / "archived"
    suffix = sessions.get_codec(codec).suffix
    rot_arc = hub_archived / f"cold-rot{suffix}"
    ev_arc = hub_archived / f"cold-ev{suffix}"
    assert rot_arc.is_file()
    assert ev_arc.is_file()

    # Archive members contain ONLY essential files (including rotated segments & usage-evidence).
    expected_rot = {
        "events.jsonl",
        "events.1.jsonl",
        "usage-evidence.json",
        "workspace.yaml",
        "origin.json",
        "review-annotations.json",
        "context.json",
        "checkpoints/index.md",
    }
    assert _archive_members(rot_arc) == expected_rot
    assert _archive_members(ev_arc) == expected_rot - {"events.1.jsonl"}

    # Uncompressed metadata sidecars exist beside the archive.
    for sidecar in sessions.SIDECAR_MEMBERS:
        assert (hub_archived / f"cold-rot.{sidecar}").is_file()

    # Under redact_secrets, zero secrets appear in archives, sidecars, receipts, or output.
    if redact:
        assert not _has_secret(_all_archive_bytes(rot_arc))
        assert not _has_secret(_all_archive_bytes(ev_arc))
        assert not _has_secret(captured.out + captured.err)
        for sidecar in sessions.SIDECAR_MEMBERS:
            assert not _has_secret((hub_archived / f"cold-rot.{sidecar}").read_bytes())
        assert MARKER in (hub_archived / "cold-rot.workspace.yaml").read_text(encoding="utf-8")
        ctx_bytes = sessions.codec_for_archive(rot_arc).read_member(rot_arc, "context.json")
        assert ctx_bytes is not None and MARKER in ctx_bytes.decode("utf-8")

    # Doctor reports zero warnings on the hub (both live sessions and archives verified).
    assert engine.do_doctor(cfg) == 0
    doctor_out = capsys.readouterr().out
    rows = [line for line in doctor_out.splitlines() if "session protection" in line]
    assert len(rows) == 1
    assert "warning:" not in rows[0]

    # Transparent readback via open_events_stream() and analyze_session().
    rot_ref = sessions.SessionRef("cold-rot", "archive", rot_arc, hub_archived)
    with sessions.open_events_stream(rot_ref) as stream:
        assert stream is not None
        events = [json.loads(line) for line in stream if line.strip()]
    api_ids = [
        ev["data"]["usage"]["apiCallId"]
        for ev in events
        if ev.get("type") == "session.usage_record"
    ]
    assert api_ids == ["api-1", "api-2"]
    prompts = [ev["data"]["content"] for ev in events if ev.get("type") == "user.message"]
    assert len(prompts) == 2
    if redact:
        assert all(MARKER in p and not _has_secret(p) for p in prompts)

    # Selection metadata reads from sidecars without opening the archive.
    def _forbid_open(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("sidecar metadata read must not open archive")

    monkeypatch.setattr(zipfile, "ZipFile", _forbid_open)
    monkeypatch.setattr(tarfile, "open", _forbid_open)
    assert sessions.read_workspace(rot_ref)["id"] == "cold-rot"
    assert sessions.read_origin(rot_ref)["machine"] == "box"
    assert sessions.read_review_annotations(rot_ref)[0]["pr_number"] == 42
    monkeypatch.undo()

    # Analytics reads rotated transcript usage once AND usage-evidence.json fallback.
    rot_summary = analyze_session(rot_ref)
    assert rot_summary is not None
    assert rot_summary["usage"]["totals"]["calls"] == 2
    assert rot_summary["usage"]["totals"]["input_tokens_total"] == 1500 + 2500
    assert rot_summary["usage"]["totals"]["output_tokens"] == 200 + 300

    ev_ref = sessions.SessionRef("cold-ev", "archive", ev_arc, hub_archived)
    ev_summary = analyze_session(ev_ref)
    assert ev_summary is not None
    assert ev_summary["accounting_source"] == "usage-evidence"
    assert ev_summary["usage"]["totals"]["calls"] == 2
    assert ev_summary["usage"]["totals"]["input_tokens_total"] == 7500 * 2


# --- compact-hub with session_files: essential & redact_secrets ---------------


@pytest.mark.parametrize("codec", ["zip", "targz"])
@pytest.mark.parametrize("redact", [False, True])
def test_compact_hub_essential_and_redacted_reconciles_live_duplicates(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    codec: str,
    redact: bool,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec=codec, redact=redact)
    tracked_wt = tmp_path / "live-wt"
    tracked_wt.mkdir()
    tracked_norm = os.path.normcase(os.path.normpath(str(tracked_wt)))
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: {tracked_norm})

    hub_state = dest / "box" / "session-state"
    cold = _write_rotated_session(
        hub_state, "hub-cold", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    tracked = _write_rotated_session(
        hub_state, "hub-tracked", updated=NOW - timedelta(days=50), cwd=str(tracked_wt),
    )
    recent = _write_rotated_session(
        hub_state, "hub-recent", updated=NOW - timedelta(days=3), cwd="C:/repo/gone",
    )

    rc = engine.do_compact_hub(cfg, dry_run=False, verbose=True)
    out = capsys.readouterr().out
    assert rc == 0
    assert "compacted 1 hub session(s); reconciled 1 duplicate(s)" in out
    assert not cold.exists()
    assert tracked.is_dir()
    assert recent.is_dir()

    hub_archived = dest / "box" / "archived"
    arc = hub_archived / f"hub-cold{sessions.get_codec(codec).suffix}"
    assert arc.is_file()
    members = _archive_members(arc)
    assert all(protection.is_essential_member(m) for m in members)
    assert {"events.jsonl", "events.1.jsonl", "usage-evidence.json"} <= members
    if redact:
        assert not _has_secret(_all_archive_bytes(arc))
        for sidecar in sessions.SIDECAR_MEMBERS:
            assert not _has_secret((hub_archived / f"hub-cold.{sidecar}").read_bytes())

    ref = sessions.SessionRef("hub-cold", "archive", arc, hub_archived)
    summary = analyze_session(ref)
    assert summary is not None
    assert summary["usage"]["totals"]["calls"] == 2
    assert summary["usage"]["totals"]["input_tokens_total"] == 4000


def test_compact_hub_refuses_remote_target_under_essential(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, _src, _dest = _make_cfg(tmp_path, codec="zip", files="essential", target="ssh")
    assert engine.do_compact_hub(cfg, dry_run=False, verbose=False) == 1
    assert "supported only by the local and onedrive targets" in capsys.readouterr().err


# --- Fail-closed guarantees ---------------------------------------------------


@pytest.mark.parametrize("codec", ["zip", "targz"])
def test_redacted_essential_compact_fails_closed_on_malformed_transcript(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    codec: str,
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec=codec, redact=True)
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: set())
    state = src / "session-state"
    broken = _write_rotated_session(
        state, "broken-1", updated=NOW - timedelta(days=45), cwd="C:/repo/gone",
    )
    # Corrupt rotated events.1.jsonl with an incomplete secret-bearing line.
    with (broken / "events.1.jsonl").open("ab") as fh:
        fh.write(b'{"type": "user.message", "data": "' + _gh().encode("utf-8"))

    result = compact_mod.run_compact(cfg)
    assert result.compacted == 0
    assert len(result.failed) == 1
    assert "incomplete-record" in result.failed[0]
    assert not _has_secret(result.failed[0])
    # Live copy MUST remain intact; no archive or sidecar created.
    assert broken.is_dir()
    assert not cfg.compact_archive_root.exists() or list(cfg.compact_archive_root.iterdir()) == []

    # Same fail-closed guarantee for hub compaction.
    hub_state = dest / "box" / "session-state"
    hub_broken = _write_rotated_session(
        hub_state, "hub-broken", updated=NOW - timedelta(days=45), cwd="C:/repo/gone",
    )
    with (hub_broken / "events.jsonl").open("ab") as fh:
        fh.write(b"{malformed " + _gh().encode("utf-8") + b"}\n")
    assert engine.do_compact_hub(cfg, dry_run=False, verbose=False) == 0
    out = capsys.readouterr().out
    assert "compacted 0 hub session(s); reconciled 0 duplicate(s)" in out
    assert hub_broken.is_dir()
    assert not sessions.is_archived("hub-broken", dest / "box" / "archived", codec)


def test_unverified_or_nonessential_archive_blocked_from_push_and_reconcile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    # Build a legacy unprotected (non-essential + unredacted) archive in local archive_root.
    raw_src = _write_rotated_session(
        src / "session-state", "legacy-1", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    sessions.archive_session(raw_src, cfg.compact_archive_root, codec="zip")

    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    push_res = target.push_archives(cfg.compact_archive_root, "box")
    assert push_res.ok
    assert push_res.file_count == 0
    assert "skipped 1" in push_res.detail
    assert not (dest / "box" / "archived" / "legacy-1.zip").exists()

    # Even if an unprojected/unredacted archive already sits on the hub,
    # reconcile_hub MUST refuse to reclaim the live hub copy (fail-closed)
    # and doctor MUST warn.
    hub_live = _write_rotated_session(
        dest / "box" / "session-state",
        "legacy-hub",
        updated=NOW - timedelta(days=50),
        cwd="C:/repo/gone",
    )
    sessions.archive_session(hub_live, dest / "box" / "archived", codec="zip")
    assert target.reconcile_hub("box") == 0
    assert hub_live.is_dir()

    assert engine.do_doctor(cfg) == 0
    rows = [line for line in capsys.readouterr().out.splitlines() if "session protection" in line]
    assert len(rows) == 1 and "warning:" in rows[0]


def test_accounting_incomplete_blocks_essential_compaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, src, _dest = _make_cfg(
        tmp_path, codec="zip", redact=False, files="essential", usage_capture=True,
    )
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: set())
    cold = _write_rotated_session(
        src / "session-state", "cold-acct", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    # Remove synthetic pre-written usage-evidence.json so usage_capture runs cleanly;
    # missing session-store.db -> accounting_complete is False -> compaction must not run.
    (cold / "usage-evidence.json").unlink()
    code = engine.run_sync(cfg)
    _ = capsys.readouterr()
    assert code == 0
    assert cold.is_dir()
    assert not sessions.is_archived("cold-acct", cfg.compact_archive_root, "zip")


def test_standalone_compact_refuses_redact_with_session_files_all(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, src, _dest = _make_cfg(tmp_path, codec="zip", redact=True, files="all")
    cold = _write_rotated_session(
        src / "session-state", "cold-all", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    parser = engine.build_parser()
    args = parser.parse_args(["compact"])
    from agent_logger.sync.events_prune_cli import run_compact_command

    assert run_compact_command(cfg, args) == 1
    assert "not supported with sync.redact_secrets" in capsys.readouterr().err
    assert cold.is_dir()


def test_protected_archive_rejects_symlinked_essential_member(tmp_path: Path) -> None:
    sess = tmp_path / "sess-sym"
    sess.mkdir()
    outside = tmp_path / "outside.jsonl"
    outside.write_text('{"type": "session.start"}\n', encoding="utf-8")
    try:
        (sess / "events.jsonl").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable on this platform/privilege level")
    settings = protection.ProtectionSettings(session_files="essential")
    with pytest.raises(protected_archive.ProtectedArchiveError, match="symlink"):
        protected_archive.archive_protected_session(
            sess, tmp_path / "store", codec="zip", protection=settings,
        )
