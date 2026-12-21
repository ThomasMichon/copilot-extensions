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


def _reclaim_supported(tmp_path: Path) -> bool:
    from agent_logger.sync import protected_archive_reclaim

    return protected_archive_reclaim.probe_exclusive_reclamation_supported(tmp_path)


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

    # Local cold untracked dirs reclaimed where exclusive writer exclusion is
    # supported (retained under the documented archive-only fallback otherwise).
    if _reclaim_supported(tmp_path):
        assert not old_rot.exists()
        assert not old_ev.exists()
    else:
        assert old_rot.is_dir()
        assert old_ev.is_dir()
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
    if _reclaim_supported(tmp_path):
        assert "compacted 1 hub session(s); reconciled 1 duplicate(s)" in out
        assert not cold.exists()
    else:
        assert "compacted 1 hub session(s); reconciled 0 duplicate(s)" in out
        assert cold.is_dir()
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


# --- Regression tests for review findings ------------------------------------


def test_stale_sidecar_is_removed_and_never_certified(tmp_path: Path) -> None:
    src_state = tmp_path / "copilot" / "session-state"
    sess = _write_rotated_session(
        src_state, "stale-sc", updated=NOW - timedelta(days=45), cwd="C:/repo/gone",
    )
    # Remove origin.json from current source, but leave an older unredacted
    # origin.json sidecar behind in the archive store.
    (sess / "origin.json").unlink()
    store = tmp_path / "archived-sessions"
    store.mkdir()
    stale_origin = store / "stale-sc.origin.json"
    stale_origin.write_text(json.dumps({"leaked": _gh()}), encoding="utf-8")

    settings = protection.ProtectionSettings(redact_secrets=True, session_files="essential")
    ref = protected_archive.archive_protected_session(
        sess, store, codec="zip", protection=settings,
    )
    assert not stale_origin.exists()
    assert protected_archive.has_valid_archive_receipt(store, ref, settings)

    hub = tmp_path / "hub"
    target = LocalTarget({"path": str(hub)})
    target.protection = settings
    res = target.push_archives(store, "box")
    assert res.ok
    assert not (hub / "box" / "archived" / "stale-sc.origin.json").exists()
    assert not any(_has_secret(p.read_bytes()) for p in (hub / "box" / "archived").rglob("*") if p.is_file())


def test_divergent_incumbent_archive_is_preserved_on_failure(tmp_path: Path) -> None:
    src_state = tmp_path / "copilot" / "session-state"
    sess = _write_rotated_session(
        src_state, "incumbent-1", updated=NOW - timedelta(days=45), cwd="C:/repo/gone",
    )
    store = tmp_path / "archived-sessions"
    # Existing full (non-essential) tar.gz archive in store.
    incumbent = sessions.archive_session(sess, store, codec="targz")
    assert incumbent.path.is_file()

    settings = protection.ProtectionSettings(redact_secrets=False, session_files="essential")
    with pytest.raises(protected_archive.ProtectedArchiveError, match="divergent incumbent"):
        protected_archive.archive_protected_session(
            sess, store, codec="zip", protection=settings,
        )

    # No conflicting .zip was left behind, and the incumbent .tar.gz stays readable.
    assert not (store / "incumbent-1.zip").exists()
    resolved = sessions.resolve_ref("incumbent-1", tmp_path / "empty-state", store)
    assert resolved is not None and resolved.path == incumbent.path
    assert sessions.verify_archive(resolved)


def test_live_append_during_archival_aborts_promotion_and_reclamation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    src_state = tmp_path / "copilot" / "session-state"
    sess = _write_rotated_session(
        src_state, "mutating-1", updated=NOW - timedelta(days=45), cwd="C:/repo/gone",
    )
    store = tmp_path / "archived-sessions"
    settings = protection.ProtectionSettings(redact_secrets=True, session_files="essential")

    real_archive = sessions.archive_session

    def _append_during_archive(session_dir: Path, target_store: Path, *, codec: str = "targz") -> sessions.SessionRef:
        ref = real_archive(session_dir, target_store, codec=codec)
        # Simulate new rotated history arriving in the live dir mid-archival.
        (sess / "events.2.jsonl").write_text('{"type": "late"}\n', encoding="utf-8")
        return ref

    monkeypatch.setattr(sessions, "archive_session", _append_during_archive)
    live_ref = sessions.SessionRef("mutating-1", "live", sess)
    with pytest.raises(protected_archive.ProtectedArchiveError, match="changed during archival"):
        compact_mod.compact_session(
            live_ref, store, codec="zip", reclaim=True, protection=settings,
        )
    # Live session (including new events.2.jsonl) stays intact; nothing promoted to store.
    assert sess.is_dir()
    assert (sess / "events.2.jsonl").is_file()
    assert not (store / "mutating-1.zip").exists()


def test_reconcile_hub_retains_resumed_session_with_newer_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: set())

    hub_state = dest / "box" / "session-state"
    hub_archived = dest / "box" / "archived"
    live = _write_rotated_session(
        hub_state, "resumed-1", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    # Archive initial cold state into hub_archived.
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )
    # Simulate session resumption: newer turn arrives in live hub directory.
    with (live / "events.jsonl").open("ab") as fh:
        fh.write(
            (
                json.dumps(
                    {
                        "type": "user.message",
                        "timestamp": "2026-03-10T12:00:00Z",
                        "data": {"content": "Resumed session turn"},
                    }
                )
                + "\n"
            ).encode("utf-8")
        )

    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    # Reconciliation MUST retain the newer live hub directory rather than deleting it.
    assert target.reconcile_hub("box") == 0
    assert live.is_dir()
    assert "Resumed session turn" in (live / "events.jsonl").read_text(encoding="utf-8")


def test_hub_session_with_unresolved_live_deferral_is_not_compacted_or_reclaimed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: set())

    hub_machine = dest / "box"
    hub_state = hub_machine / "session-state"
    live = _write_rotated_session(
        hub_state, "deferred-hub", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    # Remove events.1.jsonl from live hub and record it as deferred in the live receipt.
    (live / "events.1.jsonl").unlink()
    receipt_dir = hub_machine / protection.RECEIPT_DIR
    receipt_dir.mkdir(parents=True)
    payload = protection.encode_receipt(
        "deferred-hub",
        cfg.sync_protection.transform_fingerprint(),
        {
            "events.jsonl": protection.published_entry(10, 20, 10, 20, protection.Outcome(records=1)),
            "events.1.jsonl": protection.unpublished_entry(
                protection.DEFERRED,
                protection.REASON_INCOMPLETE_RECORD,
                100,
                200,
                protection.PRIOR_COPY_NONE,
                None,
            ),
        },
    )
    assert payload is not None
    (receipt_dir / "deferred-hub.json").write_bytes(payload)

    assert engine.do_compact_hub(cfg, dry_run=False, verbose=False) == 0
    out = capsys.readouterr().out
    assert "compacted 0 hub session(s); reconciled 0 duplicate(s)" in out
    assert live.is_dir()
    assert (receipt_dir / "deferred-hub.json").is_file()
    assert not sessions.is_archived("deferred-hub", hub_machine / "archived", "zip")


def test_warm_push_archives_reuses_receipts_without_rehashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    sess = _write_rotated_session(
        src / "session-state", "warm-1", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=cfg.sync_protection,
    )

    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    cold_res = target.push_archives(cfg.compact_archive_root, "box")
    assert cold_res.ok and cold_res.file_count >= 2

    # Warm pass must not decompress/hash unchanged single-codec receipted archives.
    def _forbid_digest(self: object, archive: Path) -> dict[str, Any]:
        raise AssertionError(f"warm push should not rehash {archive}")

    monkeypatch.setattr(sessions.ZipCodec, "member_digests", _forbid_digest)
    warm_res = target.push_archives(cfg.compact_archive_root, "box")
    assert warm_res.ok and warm_res.file_count == 0


def test_malformed_live_receipt_essential_entry_blocks_compaction_and_reconcile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: set())

    hub_machine = dest / "box"
    live = _write_rotated_session(
        hub_machine / "session-state", "malformed-rcpt", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    (live / "events.1.jsonl").unlink()
    receipt_dir = hub_machine / protection.RECEIPT_DIR
    receipt_dir.mkdir(parents=True)
    # Missing source_size would be dropped by decode_receipt(); strict admission must reject it.
    (receipt_dir / "malformed-rcpt.json").write_text(
        json.dumps(
            {
                "schema": protection.RECEIPT_SCHEMA,
                "session_id": "malformed-rcpt",
                "settings": cfg.sync_protection.transform_fingerprint(),
                "files": {
                    "events.1.jsonl": {"state": "deferred", "reason": "incomplete-record"},
                },
            }
        ),
        encoding="utf-8",
    )

    assert engine.do_compact_hub(cfg, dry_run=False, verbose=False) == 0
    assert "compacted 0 hub session(s); reconciled 0 duplicate(s)" in capsys.readouterr().out
    assert live.is_dir()


def test_reconcile_hub_retains_live_session_appended_during_archive_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_state = dest / "box" / "session-state"
    hub_archived = dest / "box" / "archived"
    live = _write_rotated_session(
        hub_state, "race-hash", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_digests = sessions.ZipCodec.member_digests
    appended = False

    def _hash_then_append(self: sessions.ZipCodec, archive: Path) -> dict[str, Any]:
        nonlocal appended
        result = real_digests(self, archive)
        if not appended and archive.name == "race-hash.zip":
            appended = True
            with (live / "events.jsonl").open("ab") as fh:
                fh.write(b'{"type":"user.message","data":{"content":"arrived during hash"}}\n')
        return result

    monkeypatch.setattr(sessions.ZipCodec, "member_digests", _hash_then_append)
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0
    assert live.is_dir()
    assert "arrived during hash" in (live / "events.jsonl").read_text(encoding="utf-8")


def test_failed_atomic_promotion_preserves_incumbent_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_logger.sync.targets import filesystem as fs_mod

    src_state = tmp_path / "copilot" / "session-state"
    sess = _write_rotated_session(
        src_state, "inc-keep", updated=NOW - timedelta(days=45), cwd="C:/repo/gone",
    )
    store = tmp_path / "archived-sessions"
    settings = protection.ProtectionSettings(redact_secrets=True, session_files="essential")
    first = protected_archive.archive_protected_session(
        sess, store, codec="zip", protection=settings,
    )
    original_bytes = first.path.read_bytes()

    real_replace = fs_mod._durable_replace

    def _fail_replace(src: Path, dst: Path) -> None:
        if dst == first.path:
            raise OSError("simulated rename failure")
        real_replace(src, dst)

    monkeypatch.setattr(fs_mod, "_durable_replace", _fail_replace)
    with pytest.raises(OSError, match="simulated rename failure"):
        protected_archive.archive_protected_session(
            sess, store, codec="zip", protection=settings,
        )
    # Incumbent archive was never unlinked and stays byte-identical and valid.
    assert first.path.read_bytes() == original_bytes
    assert sessions.verify_archive(first)


def test_remove_archive_rejects_symlinked_receipt_directory(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "sym-rcpt.json"
    victim.write_text('{"keep": true}\n', encoding="utf-8")

    store = tmp_path / "store"
    store.mkdir()
    try:
        (store / protection.RECEIPT_DIR).symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable on this platform/privilege level")

    src = _write_rotated_session(
        tmp_path / "copilot" / "session-state",
        "sym-rcpt",
        updated=NOW - timedelta(days=45),
        cwd="C:/repo/gone",
    )
    ref = sessions.archive_session(src, store, codec="zip")
    sessions.remove_archive(ref)
    assert not ref.path.exists()
    # Redirected target outside the store must NOT have been deleted.
    assert victim.is_file()


def test_dual_codec_same_id_archives_retain_valid_receipts_for_push_and_doctor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    sess = _write_rotated_session(
        src / "session-state", "dual-1", updated=NOW - timedelta(days=45), cwd="C:/repo/gone",
    )
    settings = cfg.sync_protection
    tar_ref = protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="targz", protection=settings,
    )
    zip_ref = protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )
    assert protected_archive.has_valid_archive_receipt(cfg.compact_archive_root, tar_ref, settings)
    assert protected_archive.has_valid_archive_receipt(cfg.compact_archive_root, zip_ref, settings)

    target = LocalTarget({"path": str(dest)})
    target.protection = settings
    res = target.push_archives(cfg.compact_archive_root, "box")
    assert res.ok
    hub_archived = dest / "box" / "archived"
    assert (hub_archived / "dual-1.tar.gz").is_file()
    assert (hub_archived / "dual-1.zip").is_file()

    assert engine.do_doctor(cfg) == 0
    rows = [line for line in capsys.readouterr().out.splitlines() if "session protection" in line]
    assert len(rows) == 1 and "warning:" not in rows[0]


def test_directory_at_essential_member_path_is_rejected(tmp_path: Path) -> None:
    src_state = tmp_path / "copilot" / "session-state"
    sess = _write_rotated_session(
        src_state, "dir-member", updated=NOW - timedelta(days=45), cwd="C:/repo/gone",
    )
    (sess / "usage-evidence.json").unlink()
    (sess / "usage-evidence.json").mkdir()
    (sess / "usage-evidence.json" / "nested.txt").write_text("keep", encoding="utf-8")

    settings = protection.ProtectionSettings(session_files="essential")
    with pytest.raises(protected_archive.ProtectedArchiveError, match="directory"):
        protected_archive.archive_protected_session(
            sess, tmp_path / "store", codec="zip", protection=settings,
        )
    assert (sess / "usage-evidence.json" / "nested.txt").is_file()


def test_published_receipt_missing_destination_essential_file_blocks_hub_compaction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: set())

    hub_machine = dest / "box"
    live = _write_rotated_session(
        hub_machine / "session-state", "missing-seg", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    ev_st = (live / "events.jsonl").stat()
    # Receipt claims events.1.jsonl was published, but the file hasn't arrived yet.
    (live / "events.1.jsonl").unlink()
    receipt_dir = hub_machine / protection.RECEIPT_DIR
    receipt_dir.mkdir(parents=True)
    payload = protection.encode_receipt(
        "missing-seg",
        cfg.sync_protection.transform_fingerprint(),
        {
            "events.jsonl": protection.published_entry(
                ev_st.st_size, ev_st.st_mtime_ns, ev_st.st_size, ev_st.st_mtime_ns,
                protection.Outcome(records=1),
            ),
            "events.1.jsonl": protection.published_entry(
                500, 1000, 500, 1000, protection.Outcome(records=1),
            ),
        },
    )
    assert payload is not None
    (receipt_dir / "missing-seg.json").write_bytes(payload)

    assert engine.do_compact_hub(cfg, dry_run=False, verbose=False) == 0
    assert "compacted 0 hub session(s); reconciled 0 duplicate(s)" in capsys.readouterr().out
    assert live.is_dir()
    assert (receipt_dir / "missing-seg.json").is_file()


def test_append_during_disposal_preparation_aborts_local_and_hub_reclamation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    settings = cfg.sync_protection

    # 1. Local reclamation: append during pre-delete require_disposable_tree walk.
    from agent_logger.sync import protected_archive_reclaim

    local_sess = _write_rotated_session(
        src / "session-state", "disposal-local", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    from agent_logger.sync.worktree_state_preservation import (
        require_disposable_tree as real_disposable,
    )

    def _append_on_local_disposal(path: Path) -> None:
        real_disposable(path)
        if path == local_sess:
            with (local_sess / "events.jsonl").open("ab") as fh:
                fh.write(b'{"type":"user.message","data":{"content":"late local"}}\n')

    monkeypatch.setattr(
        protected_archive_reclaim, "require_disposable_tree", _append_on_local_disposal,
    )
    with pytest.raises(protected_archive.ProtectedArchiveError, match="changed before reclamation"):
        compact_mod.compact_session(
            sessions.SessionRef("disposal-local", "live", local_sess),
            cfg.compact_archive_root,
            codec="zip",
            reclaim=True,
            protection=settings,
        )
    assert local_sess.is_dir()
    assert "late local" in (local_sess / "events.jsonl").read_text(encoding="utf-8")

    # 2. Hub reconciliation: append during pre-delete disposal walk retains live dir and receipt.
    monkeypatch.setattr(protected_archive_reclaim, "require_disposable_tree", real_disposable)
    hub_machine = dest / "box"
    hub_live = _write_rotated_session(
        hub_machine / "session-state", "disposal-hub", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        hub_live, hub_machine / "archived", codec="zip", protection=settings,
    )

    def _append_on_hub_disposal(path: Path) -> None:
        real_disposable(path)
        if path == hub_live:
            with (hub_live / "events.jsonl").open("ab") as fh:
                fh.write(b'{"type":"user.message","data":{"content":"late hub"}}\n')

    monkeypatch.setattr(
        protected_archive_reclaim, "require_disposable_tree", _append_on_hub_disposal,
    )
    target = LocalTarget({"path": str(dest)})
    target.protection = settings
    assert target.reconcile_hub("box") == 0
    assert hub_live.is_dir()
    assert "late hub" in (hub_live / "events.jsonl").read_text(encoding="utf-8")


def test_push_archives_preserves_incumbent_on_rename_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_logger.sync.targets import filesystem as fs_mod

    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    settings = cfg.sync_protection
    sess = _write_rotated_session(
        src / "session-state", "push-inc", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )
    target = LocalTarget({"path": str(dest)})
    target.protection = settings
    assert target.push_archives(cfg.compact_archive_root, "box").ok
    hub_arc = dest / "box" / "archived" / "push-inc.zip"
    incumbent_bytes = hub_arc.read_bytes()

    # Re-archive updated source so push needs to replace hub_arc.
    with (sess / "events.jsonl").open("ab") as fh:
        fh.write(b'{"type":"user.message","data":{"content":"v2"}}\n')
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )

    real_replace = fs_mod._durable_replace

    def _fail_hub_replace(src_p: Path, dst_p: Path) -> None:
        if dst_p == hub_arc:
            raise OSError("simulated sharing violation")
        real_replace(src_p, dst_p)

    monkeypatch.setattr(fs_mod, "_durable_replace", _fail_hub_replace)
    res = target.push_archives(cfg.compact_archive_root, "box")
    assert not res.ok
    # Incumbent hub archive stays intact and byte-identical.
    assert hub_arc.read_bytes() == incumbent_bytes


@pytest.mark.parametrize("swap_kind", ["archive", "sidecar"])
def test_push_archives_fails_closed_when_source_replaced_after_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap_kind: str,
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    settings = cfg.sync_protection
    sess = _write_rotated_session(
        src / "session-state", "swap-src", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    ref = protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )
    real_verify = protected_archive.verified_protected_archive_digests

    def _swap_after_verify(
        arc_ref: sessions.SessionRef, prot: protection.ProtectionSettings, *, require_receipt: bool = False,
    ) -> dict[str, Any] | None:
        digests = real_verify(arc_ref, prot, require_receipt=require_receipt)
        if swap_kind == "archive":
            # Replace archive with unredacted copy after validation succeeded.
            sessions.get_codec("zip").archive_dir(sess, ref.path)
        else:
            (cfg.compact_archive_root / "swap-src.workspace.yaml").write_text(
                f"id: swap-src\nsummary: {_gh()}\n", encoding="utf-8",
            )
        return digests

    monkeypatch.setattr(protected_archive, "verified_protected_archive_digests", _swap_after_verify)
    target = LocalTarget({"path": str(dest)})
    target.protection = settings
    res = target.push_archives(cfg.compact_archive_root, "box")
    assert not res.ok
    assert not (dest / "box" / "archived" / "swap-src.zip").exists()
    assert not (dest / "box" / "archived" / protection.RECEIPT_DIR / "swap-src.json").exists()


def test_reclaim_rolls_back_quarantine_on_post_snapshot_write_and_active_annotation_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_logger.sync.lock import sync_lock

    cfg, src, _dest = _make_cfg(tmp_path, codec="zip", redact=True)
    settings = cfg.sync_protection

    # 1. Event appended AFTER the pre-rename snapshot check, right as quarantine rename runs.
    sess_write = _write_rotated_session(
        src / "session-state", "post-check-write", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    real_rename = os.rename
    injected = False

    def _write_before_rename(src_p: str | os.PathLike[str], dst_p: str | os.PathLike[str]) -> None:
        nonlocal injected
        if not injected and Path(str(src_p)).name == "post-check-write":
            injected = True
            with (sess_write / "events.jsonl").open("ab") as fh:
                fh.write(b'{"type":"user.message","data":{"content":"post-snapshot append"}}\n')
        real_rename(src_p, dst_p)

    monkeypatch.setattr(os, "rename", _write_before_rename)
    with pytest.raises(protected_archive.ProtectedArchiveError, match="changed before reclamation"):
        compact_mod.compact_session(
            sessions.SessionRef("post-check-write", "live", sess_write),
            cfg.compact_archive_root,
            codec="zip",
            reclaim=True,
            protection=settings,
        )
    monkeypatch.setattr(os, "rename", real_rename)
    # Quarantine rolled back cleanly: live session and appended event remain intact.
    assert sess_write.is_dir()
    assert "post-snapshot append" in (sess_write / "events.jsonl").read_text(encoding="utf-8")

    # 2. Active review-annotations lock blocks reclamation without deleting the directory.
    sess_locked = _write_rotated_session(
        src / "session-state", "annot-locked", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    lock_file = sess_locked / f"{sessions.REVIEW_ANNOTATIONS_MEMBER}.lock"
    with sync_lock(lock_file, timeout=1) as held:
        assert held
        with pytest.raises(
            protected_archive.ProtectedArchiveError, match="changed before reclamation",
        ):
            compact_mod.compact_session(
                sessions.SessionRef("annot-locked", "live", sess_locked),
                cfg.compact_archive_root,
                codec="zip",
                reclaim=True,
                protection=settings,
            )
    assert sess_locked.is_dir()


def test_staging_succeeds_under_symlinked_tmpdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_tmp = tmp_path / "real-tmp"
    real_tmp.mkdir()
    link_tmp = tmp_path / "link-tmp"
    try:
        link_tmp.symlink_to(real_tmp, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable on this platform/privilege level")

    monkeypatch.setenv("TMPDIR", str(link_tmp))
    monkeypatch.setenv("TEMP", str(link_tmp))
    monkeypatch.setenv("TMP", str(link_tmp))
    import tempfile as _tempfile

    monkeypatch.setattr(_tempfile, "tempdir", str(link_tmp))

    sess = _write_rotated_session(
        tmp_path / "copilot" / "session-state",
        "sym-tmp",
        updated=NOW - timedelta(days=50),
        cwd="C:/repo/gone",
    )
    settings = protection.ProtectionSettings(redact_secrets=True, session_files="essential")
    ref = protected_archive.archive_protected_session(
        sess, tmp_path / "store", codec="zip", protection=settings,
    )
    assert ref.path.is_file() and sessions.verify_archive(ref, member_filter=settings.member_included)


@pytest.mark.parametrize(("target_codec", "corrupt_suffix"), [("zip", ".tar.gz"), ("targz", ".zip")])
def test_corrupt_sibling_archive_does_not_abort_compaction_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_codec: str,
    corrupt_suffix: str,
) -> None:
    cfg, src, _dest = _make_cfg(tmp_path, codec=target_codec, redact=True)
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: set())

    bad_live = _write_rotated_session(
        src / "session-state", "corrupt-sib", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    good_live = _write_rotated_session(
        src / "session-state", "healthy-sib", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    cfg.compact_archive_root.mkdir(parents=True, exist_ok=True)
    (cfg.compact_archive_root / f"corrupt-sib{corrupt_suffix}").write_bytes(b"not a valid archive")

    result = compact_mod.run_compact(cfg)
    assert result.compacted == 1
    assert len(result.failed) == 1
    assert "corrupt-sib" in result.failed[0]
    assert bad_live.is_dir()
    if _reclaim_supported(tmp_path):
        assert not good_live.exists()
    else:
        assert good_live.is_dir()
    assert sessions.is_archived("healthy-sib", cfg.compact_archive_root, target_codec)


def test_reconcile_hub_scans_each_archive_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _reclaim_supported(tmp_path):
        pytest.skip("exclusive reclamation unsupported on this filesystem")
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_state = dest / "box" / "session-state"
    hub_archived = dest / "box" / "archived"
    live = _write_rotated_session(
        hub_state, "single-scan", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_digests = sessions.ZipCodec.member_digests
    calls = 0

    def _counting_digests(self: sessions.ZipCodec, archive: Path) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return real_digests(self, archive)

    monkeypatch.setattr(sessions.ZipCodec, "member_digests", _counting_digests)
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 1
    assert not live.exists()
    assert calls == 1


def test_failed_rmtree_restores_session_and_never_exposes_quarantine_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _reclaim_supported(tmp_path):
        pytest.skip("exclusive reclamation unsupported on this filesystem")
    from agent_logger.sync import protected_archive_reclaim

    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_state = dest / "box" / "session-state"
    hub_archived = dest / "box" / "archived"
    live = _write_rotated_session(
        hub_state, "rmtree-fail", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_remove = protected_archive_reclaim._remove_nonessential_tree
    monkeypatch.setattr(protected_archive_reclaim, "_remove_nonessential_tree", lambda _root: False)
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    # Simulated non-essential removal failure after verified essential commit:
    # returns 0, never exposes a quarantine ID under session-state/, and retains
    # only non-essential residue under .session-sync-reclaim/verified.* for sweep.
    assert target.reconcile_hub("box") == 0
    assert list(sessions.iter_session_refs(hub_state)) == []
    reclaim_root = dest / "box" / ".session-sync-reclaim"
    verified_dirs = [p for p in reclaim_root.iterdir() if p.name.startswith("verified.")]
    assert len(verified_dirs) == 1
    assert not (verified_dirs[0] / "events.jsonl").exists()

    # Subsequent pass with working removal sweeps the verified non-essential residue.
    monkeypatch.setattr(protected_archive_reclaim, "_remove_nonessential_tree", real_remove)
    assert target.reconcile_hub("box") == 0
    assert not reclaim_root.exists()


def test_quarantine_sweep_retains_unverified_hold_when_live_path_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_machine = dest / "box"
    hub_state = hub_machine / "session-state"
    hub_archived = hub_machine / "archived"
    live = _write_rotated_session(
        hub_state, "recreated-live", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_rename = os.rename
    injected = False

    def _mutate_and_recreate(src_p: str | os.PathLike[str], dst_p: str | os.PathLike[str]) -> None:
        nonlocal injected
        if not injected and Path(str(src_p)).name == "recreated-live":
            injected = True
            # Append unarchived event right before isolation rename, then recreate live path.
            with (live / "events.jsonl").open("ab") as fh:
                fh.write(b'{"type":"user.message","data":{"content":"unarchived hold event"}}\n')
            real_rename(src_p, dst_p)
            live.mkdir(parents=True)
            (live / "events.jsonl").write_text('{"type":"session.start","recreated":true}\n', encoding="utf-8")
            return
        real_rename(src_p, dst_p)

    monkeypatch.setattr(os, "rename", _mutate_and_recreate)
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0
    monkeypatch.setattr(os, "rename", real_rename)

    reclaim_root = hub_machine / ".session-sync-reclaim"
    hold_entries = [p for p in reclaim_root.iterdir() if p.name.startswith("hold.")]
    assert len(hold_entries) == 1
    assert "unarchived hold event" in (hold_entries[0] / "events.jsonl").read_text(encoding="utf-8")

    # Add a verified.* leftover alongside hold.* and run another reconcile sweep:
    # verified.* is swept, while unverified hold.* is preserved for recovery!
    verified_residue = reclaim_root / "verified.old-sess.abc123.tmp"
    verified_residue.mkdir()
    (verified_residue / "leftover.txt").write_text("residue", encoding="utf-8")

    assert target.reconcile_hub("box") == 0
    assert not verified_residue.exists()
    assert hold_entries[0].is_dir()
    assert "unarchived hold event" in (hold_entries[0] / "events.jsonl").read_text(encoding="utf-8")
    assert '"recreated":true' in (live / "events.jsonl").read_text(encoding="utf-8")


def test_reclaim_detects_open_handle_append_during_hold_to_verified_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_machine = dest / "box"
    hub_state = hub_machine / "session-state"
    hub_archived = hub_machine / "archived"
    live = _write_rotated_session(
        hub_state, "open-writer", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_rename = os.rename
    appended = False

    def _append_during_second_rename(
        src_p: str | os.PathLike[str], dst_p: str | os.PathLike[str],
    ) -> None:
        nonlocal appended
        src_name = Path(str(src_p)).name
        dst_name = Path(str(dst_p)).name
        if not appended and src_name.startswith("hold.") and dst_name.startswith("verified."):
            appended = True
            # Open handle to hold.*/events.jsonl appends concurrently across the
            # hold -> verified rename; post-rename check must catch it, demote,
            # and restore live without deleting the new event.
            real_rename(src_p, dst_p)
            with (Path(str(dst_p)) / "events.jsonl").open("ab") as open_handle:
                open_handle.write(b'{"type":"user.message","data":{"content":"open-handle append"}}\n')
                open_handle.flush()
            return
        real_rename(src_p, dst_p)

    monkeypatch.setattr(os, "rename", _append_during_second_rename)
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0
    monkeypatch.setattr(os, "rename", real_rename)

    assert appended
    assert live.is_dir()
    assert "open-handle append" in (live / "events.jsonl").read_text(encoding="utf-8")
    reclaim_root = hub_machine / ".session-sync-reclaim"
    if reclaim_root.exists():
        assert not [p for p in reclaim_root.iterdir() if p.name.startswith("verified.")]


def test_reclaim_restores_first_segment_when_writer_appends_mid_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_machine = dest / "box"
    hub_state = hub_machine / "session-state"
    hub_archived = hub_machine / "archived"
    live = _write_rotated_session(
        hub_state, "mid-append", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    seg1_original = (live / "events.1.jsonl").read_bytes()
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_rename = os.rename
    appended = False

    def _append_after_seg1_staged(
        src_p: str | os.PathLike[str], dst_p: str | os.PathLike[str],
    ) -> None:
        nonlocal appended
        real_rename(src_p, dst_p)
        src_path = Path(str(src_p))
        if not appended and src_path.name == "events.1.jsonl" and src_path.parent.name.startswith("verified."):
            appended = True
            # Writer appends to events.jsonl AFTER events.1.jsonl was already staged.
            with (src_path.parent / "events.jsonl").open("ab") as fh:
                fh.write(b'{"type":"user.message","data":{"content":"mid-removal append"}}\n')

    monkeypatch.setattr(os, "rename", _append_after_seg1_staged)
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0
    monkeypatch.setattr(os, "rename", real_rename)

    assert appended
    assert live.is_dir()
    # Both the earlier events.1.jsonl segment AND the newly appended event are intact!
    assert (live / "events.1.jsonl").read_bytes() == seg1_original
    assert "mid-removal append" in (live / "events.jsonl").read_text(encoding="utf-8")


def test_reclaim_preserves_new_essential_segment_arriving_during_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_machine = dest / "box"
    hub_state = hub_machine / "session-state"
    hub_archived = hub_machine / "archived"
    live = _write_rotated_session(
        hub_state, "new-seg-arrival", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    seg1_original = (live / "events.1.jsonl").read_bytes()
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_rename = os.rename
    created = False

    def _create_seg2_during_staging(
        src_p: str | os.PathLike[str], dst_p: str | os.PathLike[str],
    ) -> None:
        nonlocal created
        real_rename(src_p, dst_p)
        src_path = Path(str(src_p))
        if not created and src_path.name == "events.1.jsonl" and src_path.parent.name.startswith("verified."):
            created = True
            # Writer adds a brand-new rotated events.2.jsonl while essential members are staging.
            (src_path.parent / "events.2.jsonl").write_text(
                '{"type":"user.message","data":{"content":"brand-new rotated segment"}}\n',
                encoding="utf-8",
            )

    monkeypatch.setattr(os, "rename", _create_seg2_during_staging)
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0
    monkeypatch.setattr(os, "rename", real_rename)

    assert created
    assert live.is_dir()
    assert (live / "events.1.jsonl").read_bytes() == seg1_original
    assert (live / "events.2.jsonl").is_file()
    assert "brand-new rotated segment" in (live / "events.2.jsonl").read_text(encoding="utf-8")


def test_standalone_run_compact_captures_usage_evidence_and_requires_completeness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sqlite3

    cfg, src, _dest = _make_cfg(
        tmp_path, codec="zip", redact=False, files="essential", usage_capture=True,
    )
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: set())

    cold = _write_rotated_session(
        src / "session-state",
        "standalone-acct",
        updated=NOW - timedelta(days=50),
        cwd="C:/repo/gone",
        evidence_only=True,
    )
    (cold / "usage-evidence.json").unlink()

    # 1. Incomplete accounting (missing session-store.db) -> skips compaction, keeps live dir.
    incomplete_res = compact_mod.run_compact(cfg)
    assert incomplete_res.compacted == 0
    assert cold.is_dir()
    assert not sessions.is_archived("standalone-acct", cfg.compact_archive_root, "zip")

    # 2. Complete accounting in session-store.db -> captures usage-evidence.json before archival.
    db_path = src / "session-store.db"
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE assistant_usage_events ("
            "session_id TEXT, created_at TEXT, model TEXT, input_tokens INTEGER, "
            "output_tokens INTEGER, token_details_json TEXT)"
        )
        db.execute(
            "INSERT INTO assistant_usage_events VALUES (?, ?, ?, ?, ?, ?)",
            ("standalone-acct", "2026-02-01T10:00:05Z", "model-alpha", 6400, 320, None),
        )
        db.commit()

    complete_res = compact_mod.run_compact(cfg)
    assert complete_res.compacted == 1
    if _reclaim_supported(tmp_path):
        assert not cold.exists()
    else:
        assert cold.is_dir()
    arc = cfg.compact_archive_root / "standalone-acct.zip"
    assert arc.is_file()
    assert "usage-evidence.json" in _archive_members(arc)
    ref = sessions.SessionRef("standalone-acct", "archive", arc, cfg.compact_archive_root)
    summary = analyze_session(ref)
    assert summary is not None
    assert summary["accounting_source"] == "usage-evidence"
    assert summary["usage"]["totals"]["input_tokens_total"] == 6400


def test_nonessential_cleanup_does_not_descend_directory_junction_or_symlink(
    tmp_path: Path,
) -> None:
    if not _reclaim_supported(tmp_path):
        pytest.skip("exclusive reclamation unsupported on this filesystem")
    import stat as _stat
    import subprocess

    outside = tmp_path / "outside-target"
    outside.mkdir()
    victim = outside / "keep-me.txt"
    victim.write_text("must not be deleted", encoding="utf-8")
    os.chmod(victim, _stat.S_IREAD)

    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_state = dest / "box" / "session-state"
    hub_archived = dest / "box" / "archived"
    live = _write_rotated_session(
        hub_state, "junc-sess", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    link_dir = live / "files" / "redirected"
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_dir), str(outside)],
            capture_output=True,
            check=False,
        )
        if proc.returncode != 0:
            os.chmod(victim, _stat.S_IWRITE | _stat.S_IREAD)
            pytest.skip("directory junction creation unavailable")
    else:
        link_dir.symlink_to(outside, target_is_directory=True)

    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    try:
        # Exercise full reclamation (including _prepare_removable_and_track_snapshot
        # AND _remove_nonessential_tree): must not touch outside files or their attributes!
        assert target.reconcile_hub("box") == 1
        assert not live.exists()
        assert victim.is_file()
        assert victim.read_text(encoding="utf-8") == "must not be deleted"
        assert not (victim.stat().st_mode & _stat.S_IWUSR)
    finally:
        if victim.exists():
            os.chmod(victim, _stat.S_IWRITE | _stat.S_IREAD)


def test_restore_staged_preserves_unrestored_members_on_recreated_dest_or_rename_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_logger.sync import protected_archive_reclaim

    # 1. Destination file recreated -> staged copy must stay preserved in staged_root.
    staged = tmp_path / "staged.s1.tmp"
    verified = tmp_path / "verified.s1.tmp"
    staged.mkdir()
    verified.mkdir()
    (staged / "events.jsonl").write_text('{"important": "staged"}\n', encoding="utf-8")
    (verified / "events.jsonl").write_text('{"recreated": true}\n', encoding="utf-8")

    protected_archive_reclaim._restore_staged_essential_members(staged, verified, ["events.jsonl"])
    assert (staged / "events.jsonl").is_file()
    assert '"staged"' in (staged / "events.jsonl").read_text(encoding="utf-8")

    # 2. Rename failure -> staged copy must stay preserved in staged_root.
    staged2 = tmp_path / "staged.s2.tmp"
    verified2 = tmp_path / "verified.s2.tmp"
    staged2.mkdir()
    verified2.mkdir()
    (staged2 / "events.1.jsonl").write_text('{"important": "seg1"}\n', encoding="utf-8")
    monkeypatch.setattr(os, "rename", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("denied")))
    protected_archive_reclaim._restore_staged_essential_members(
        staged2, verified2, ["events.1.jsonl"],
    )
    assert (staged2 / "events.1.jsonl").is_file()
    assert '"seg1"' in (staged2 / "events.1.jsonl").read_text(encoding="utf-8")


def test_commit_point_open_handle_append_is_detected_and_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_logger.sync import protected_archive_reclaim

    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_machine = dest / "box"
    hub_state = hub_machine / "session-state"
    hub_archived = hub_machine / "archived"
    live = _write_rotated_session(
        hub_state, "commit-append", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    seg1_original = (live / "events.1.jsonl").read_bytes()
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_commit = protected_archive_reclaim._commit_staged_essential_members
    injected = False

    def _commit_with_open_writer(
        staged_root: Path,
        verified_path: Path,
        verified: protected_archive_reclaim.SourceSnapshot,
        moved: list[str],
    ) -> tuple[bool, bool]:
        nonlocal injected
        injected = True
        # Hold an open writer handle to staged events.jsonl right through the
        # kernel-exclusive commit (dwShareMode=0 on Windows, F_SETLEASE on Linux).
        with (staged_root / "events.jsonl").open("ab") as open_handle:
            open_handle.write(b'{"type":"user.message","data":{"content":"commit-point append"}}\n')
            open_handle.flush()
            return real_commit(staged_root, verified_path, verified, moved)

    monkeypatch.setattr(
        protected_archive_reclaim, "_commit_staged_essential_members", _commit_with_open_writer,
    )
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0

    assert injected
    # On Linux, os.rename restores all files back to live; on Windows, holding
    # open_handle across rollback prevents moving events.jsonl out of staged.*,
    # so the incomplete directory stays under hold.* and events.jsonl stays
    # preserved in staged.* (zero bytes lost, no partial live shadowing archive).
    if live.is_dir():
        assert (live / "events.1.jsonl").read_bytes() == seg1_original
        assert "commit-point append" in (live / "events.jsonl").read_text(encoding="utf-8")
    else:
        reclaim_root = hub_machine / ".session-sync-reclaim"
        staged_events = list(reclaim_root.glob("staged.*/events.jsonl"))
        hold_seg1 = list(reclaim_root.glob("hold.*/events.1.jsonl"))
        assert len(staged_events) == 1
        assert "commit-point append" in staged_events[0].read_text(encoding="utf-8")
        assert len(hold_seg1) == 1
        assert hold_seg1[0].read_bytes() == seg1_original


def test_commit_detects_append_that_closes_handle_before_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_logger.sync import protected_archive_reclaim

    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_machine = dest / "box"
    hub_state = hub_machine / "session-state"
    hub_archived = hub_machine / "archived"
    live = _write_rotated_session(
        hub_state, "closed-append", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    seg1_original = (live / "events.1.jsonl").read_bytes()
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_commit = protected_archive_reclaim._commit_staged_essential_members
    injected = False

    def _append_close_then_commit(
        staged_root: Path,
        verified_path: Path,
        verified: protected_archive_reclaim.SourceSnapshot,
        moved: list[str],
    ) -> tuple[bool, bool]:
        nonlocal injected
        injected = True
        # Writer appends and closes its handle right before kernel-exclusive commit.
        with (staged_root / "events.jsonl").open("ab") as fh:
            fh.write(b'{"type":"user.message","data":{"content":"closed-before-commit"}}\n')
        return real_commit(staged_root, verified_path, verified, moved)

    monkeypatch.setattr(
        protected_archive_reclaim, "_commit_staged_essential_members", _append_close_then_commit,
    )
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0

    assert injected
    assert live.is_dir()
    assert (live / "events.1.jsonl").read_bytes() == seg1_original
    assert "closed-before-commit" in (live / "events.jsonl").read_text(encoding="utf-8")


def test_restore_quarantine_refuses_incomplete_inventory_to_avoid_shadowing_archive(
    tmp_path: Path,
) -> None:
    from agent_logger.sync import protected_archive_reclaim

    hold = tmp_path / ".session-sync-reclaim" / "hold.partial.123.tmp"
    hold.mkdir(parents=True)
    # Missing events.1.jsonl -> must NOT restore partial live directory.
    (hold / "events.jsonl").write_text('{"type": "session.start"}\n', encoding="utf-8")
    live_path = tmp_path / "session-state" / "partial"
    live_path.parent.mkdir(parents=True)

    protected_archive_reclaim._restore_quarantine(
        hold, live_path, required_members={"events.jsonl", "events.1.jsonl"},
    )
    assert not live_path.exists()
    assert hold.is_dir()


def test_push_archives_checks_destination_sibling_compatibility_before_promoting(
    tmp_path: Path,
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    settings = cfg.sync_protection
    sess = _write_rotated_session(
        src / "session-state", "sib-diverge", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    # Publish matching initial ZIP and tar.gz on hub.
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="targz", protection=settings,
    )
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )
    target = LocalTarget({"path": str(dest)})
    target.protection = settings
    assert target.push_archives(cfg.compact_archive_root, "box").ok

    hub_archived = dest / "box" / "archived"
    incumbent_zip = (hub_archived / "sib-diverge.zip").read_bytes()
    incumbent_tar = (hub_archived / "sib-diverge.tar.gz").read_bytes()
    incumbent_ws = (hub_archived / "sib-diverge.workspace.yaml").read_bytes()

    # Source now contains ONLY an updated ZIP (tar.gz removed locally).
    (cfg.compact_archive_root / "sib-diverge.tar.gz").unlink()
    with (sess / "events.jsonl").open("ab") as fh:
        fh.write(b'{"type":"user.message","data":{"content":"newer zip only"}}\n')
    (sess / "workspace.yaml").write_text(
        f"id: sib-diverge\ncwd: C:/repo/gone\nupdated_at: {NOW.isoformat()}\nsummary: updated\n",
        encoding="utf-8",
    )
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )

    # Push MUST fail closed BEFORE replacing the hub ZIP or sidecars!
    res = target.push_archives(cfg.compact_archive_root, "box")
    assert not res.ok
    assert "divergent destination archive representation" in res.detail
    assert (hub_archived / "sib-diverge.zip").read_bytes() == incumbent_zip
    assert (hub_archived / "sib-diverge.tar.gz").read_bytes() == incumbent_tar
    assert (hub_archived / "sib-diverge.workspace.yaml").read_bytes() == incumbent_ws


def test_push_archives_recopies_same_size_sidecar_with_older_redacted_mtime(
    tmp_path: Path,
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    settings = cfg.sync_protection
    sess = _write_rotated_session(
        src / "session-state", "older-sc", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    # Initial clean workspace.yaml (no secret -> mtime preserved).
    (sess / "workspace.yaml").write_text(
        f"id: older-sc\ncwd: C:/repo/gone\nupdated_at: {(NOW - timedelta(days=50)).isoformat()}\nsummary: AAAAAAAAAA\n",
        encoding="utf-8",
    )
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )
    target = LocalTarget({"path": str(dest)})
    target.protection = settings
    assert target.push_archives(cfg.compact_archive_root, "box").ok
    hub_ws = dest / "box" / "archived" / "older-sc.workspace.yaml"
    assert "AAAAAAAAAA" in hub_ws.read_text(encoding="utf-8")

    # Update workspace.yaml with a secret that redacts to the EXACT SAME byte size
    # ("[REDACTED]" == 10 bytes == "AAAAAAAAAA"), and simulate the prior hub
    # sidecar having a newer mtime (as when redaction stamps mtime 1s older).
    (sess / "workspace.yaml").write_text(
        f"id: older-sc\ncwd: C:/repo/gone\nupdated_at: {(NOW - timedelta(days=50)).isoformat()}\nsummary: {_aws()}\n",
        encoding="utf-8",
    )
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )
    src_ws = cfg.compact_archive_root / "older-sc.workspace.yaml"
    src_st = src_ws.stat()
    os.utime(hub_ws, ns=(src_st.st_atime_ns, src_st.st_mtime_ns + 5_000_000_000))
    assert src_ws.stat().st_size == hub_ws.stat().st_size
    assert src_ws.stat().st_mtime_ns < hub_ws.stat().st_mtime_ns

    res = target.push_archives(cfg.compact_archive_root, "box")
    assert res.ok and res.file_count >= 2
    assert MARKER in hub_ws.read_text(encoding="utf-8")


def test_post_commit_arrival_stays_in_hold_quarantine_instead_of_shadowing_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _reclaim_supported(tmp_path):
        pytest.skip("exclusive reclamation unsupported on this filesystem")
    from agent_logger.sync import protected_archive_reclaim

    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_machine = dest / "box"
    hub_state = hub_machine / "session-state"
    hub_archived = hub_machine / "archived"
    live = _write_rotated_session(
        hub_state, "post-commit", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )

    real_remove = protected_archive_reclaim._remove_nonessential_tree
    arrived = False

    def _arrive_after_commit(root: Path) -> bool:
        nonlocal arrived
        if not arrived and root.name.startswith("verified."):
            arrived = True
            # Simulate a new events.jsonl arriving AFTER archived essential files were committed.
            (root / "events.jsonl").write_text(
                '{"type":"user.message","data":{"content":"post-commit late event"}}\n',
                encoding="utf-8",
            )
        return real_remove(root)

    monkeypatch.setattr(protected_archive_reclaim, "_remove_nonessential_tree", _arrive_after_commit)
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0

    assert arrived
    # Must NOT restore a partial live directory that shadows the complete archive!
    assert not live.exists()
    resolved = sessions.resolve_ref("post-commit", hub_state, hub_archived)
    assert resolved is not None and resolved.kind == "archive"
    # Late arrival stays preserved in .session-sync-reclaim/hold.* for recovery.
    hold_events = list((hub_machine / ".session-sync-reclaim").glob("hold.*/events.jsonl"))
    assert len(hold_events) == 1
    assert "post-commit late event" in hold_events[0].read_text(encoding="utf-8")


def test_doctor_warns_about_retained_reclaim_quarantine_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True, compact_enabled=False)
    _write_rotated_session(
        src / "session-state", "doc-q", updated=NOW - timedelta(days=5), cwd="C:/repo/gone",
    )
    assert engine.run_sync(cfg) == 0
    _ = capsys.readouterr()

    hold_dir = dest / "box" / ".session-sync-reclaim" / "hold.doc-q.abc.tmp"
    hold_dir.mkdir(parents=True)
    (hold_dir / "events.jsonl").write_text('{"late": true}\n', encoding="utf-8")

    assert engine.do_doctor(cfg) == 0
    rows = [line for line in capsys.readouterr().out.splitlines() if "session protection" in line]
    assert len(rows) == 1
    assert ".session-sync-reclaim/" in rows[0]
    assert "1 session tree(s) retained" in rows[0]


def test_unsupported_reclamation_filesystem_runs_idempotent_archive_only_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, src, _dest = _make_cfg(tmp_path, codec="zip", redact=True)
    monkeypatch.setattr(compact_mod, "tracked_worktree_paths", lambda: set())
    monkeypatch.setattr(protected_archive, "_probe_exclusive_reclamation_supported", lambda _d: False)

    cold = _write_rotated_session(
        src / "session-state", "no-lease", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    first = compact_mod.run_compact(cfg)
    assert first.failed == []
    assert first.compacted == 1
    assert first.reclaimed_bytes == 0
    assert cold.is_dir()
    assert sessions.is_archived("no-lease", cfg.compact_archive_root, "zip")

    # Warm second pass MUST NOT rebuild the already-current archive!
    def _forbid_rebuild(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("warm archive-only pass should not rebuild unchanged archive")

    monkeypatch.setattr(sessions, "archive_session", _forbid_rebuild)
    second = compact_mod.run_compact(cfg)
    assert second.failed == []
    assert second.compacted == 1
    assert cold.is_dir()


def test_linux_write_lease_break_does_not_terminate_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    import sys as _sys
    import time as _time

    from agent_logger.sync import protected_archive_reclaim

    if _sys.platform != "linux":
        pytest.skip("Linux F_SETLEASE/SIGIO test")
    if not protected_archive_reclaim.probe_exclusive_reclamation_supported(tmp_path):
        pytest.skip("filesystem does not support Linux F_SETLEASE")

    staged = tmp_path / "staged.lease.tmp"
    verified_dir = tmp_path / "verified.lease.tmp"
    staged.mkdir()
    verified_dir.mkdir()
    ev = staged / "events.jsonl"
    ev.write_text('{"type": "session.start"}\n', encoding="utf-8")
    st = ev.lstat()
    snap = {"events.jsonl": (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)}

    real_unlink = os.unlink
    writer_proc: list[subprocess.Popen[bytes]] = []

    def _blocking_writer_during_unlink(path: str | os.PathLike[str]) -> None:
        if not writer_proc and Path(str(path)) == ev:
            # Start a competing blocking writer that opens the leased file and
            # appends after lease release; SIGIO must not terminate us, and the
            # hardlink rollback must preserve the writer's bytes on disk!
            proc = subprocess.Popen(
                [
                    _sys.executable,
                    "-c",
                    (
                        f"with open({str(path)!r}, 'ab') as f:\n"
                        "    f.write(b'{\"type\":\"late-blocked-writer\"}\\n')\n"
                        "    f.flush()\n"
                    ),
                ]
            )
            writer_proc.append(proc)
            _time.sleep(0.15)
        real_unlink(path)

    monkeypatch.setattr(os, "unlink", _blocking_writer_during_unlink)
    result = protected_archive_reclaim._commit_staged_posix_with_leases(
        staged, verified_dir, snap, ["events.jsonl"],
    )
    monkeypatch.setattr(os, "unlink", real_unlink)
    assert result == (False, True)
    assert writer_proc
    writer_proc[0].wait(timeout=10)
    assert writer_proc[0].returncode == 0
    # Writer's bytes MUST remain recoverable on disk in the restored file!
    restored = verified_dir / "events.jsonl"
    assert restored.is_file()
    assert "late-blocked-writer" in restored.read_text(encoding="utf-8")


def test_linux_backup_unlink_lease_break_does_not_report_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import signal as _signal
    import sys as _sys

    from agent_logger.sync import protected_archive_reclaim

    if _sys.platform != "linux":
        pytest.skip("Linux F_SETLEASE/SIGIO test")
    if not protected_archive_reclaim.probe_exclusive_reclamation_supported(tmp_path):
        pytest.skip("filesystem does not support Linux F_SETLEASE")

    staged = tmp_path / "staged.bakbreak.tmp"
    verified_dir = tmp_path / "verified.bakbreak.tmp"
    staged.mkdir()
    verified_dir.mkdir()
    ev = staged / "events.jsonl"
    ev.write_text('{"type": "session.start"}\n', encoding="utf-8")
    st = ev.lstat()
    snap = {"events.jsonl": (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)}

    real_unlink = os.unlink
    fired = False

    def _signal_during_bak_unlink(path: str | os.PathLike[str]) -> None:
        nonlocal fired
        p = Path(str(path))
        if not fired and p.name == "events.jsonl" and p.parent.name.endswith(".bak"):
            fired = True
            sigio: int | None = getattr(_signal, "SIGIO", None)
            assert sigio is not None
            os.kill(os.getpid(), sigio)
        real_unlink(path)

    monkeypatch.setattr(os, "unlink", _signal_during_bak_unlink)
    result = protected_archive_reclaim._commit_staged_posix_with_leases(
        staged, verified_dir, snap, ["events.jsonl"],
    )
    monkeypatch.setattr(os, "unlink", real_unlink)
    assert fired
    assert result == (False, True)
    # Recovery copy preserved under hold.* rather than silently reporting success.
    recovery = tmp_path / f"hold.{staged.name}" / "events.jsonl"
    assert recovery.is_file()
    assert "session.start" in recovery.read_text(encoding="utf-8")


def test_reconcile_hub_aborts_if_archive_replaced_after_digest_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    hub_state = dest / "box" / "session-state"
    hub_archived = dest / "box" / "archived"
    live = _write_rotated_session(
        hub_state, "arc-replaced", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    arc_ref = protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )
    real_digests = protected_archive.verified_protected_archive_digests

    def _replace_after_verify(
        ref: sessions.SessionRef, prot: protection.ProtectionSettings, *, require_receipt: bool = False,
    ) -> dict[str, Any] | None:
        digests = real_digests(ref, prot, require_receipt=require_receipt)
        # Simulate OneDrive replacing the hub archive with a different copy after verification.
        st = arc_ref.path.stat()
        os.utime(arc_ref.path, ns=(st.st_atime_ns, st.st_mtime_ns + 3_000_000_000))
        return digests

    monkeypatch.setattr(protected_archive, "verified_protected_archive_digests", _replace_after_verify)
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0
    assert live.is_dir()


def test_quarantine_sweep_preserves_marked_worktree_state_namespace(tmp_path: Path) -> None:
    from agent_logger.sync import protected_archive_reclaim

    reclaim_root = tmp_path / ".session-sync-reclaim"
    marked = reclaim_root / "verified.wt-evidence.123.tmp"
    marked.mkdir(parents=True)
    marker = marked / ".collection-namespace.json"
    marker.write_text('{"schema": 1, "kind": "worktree-state"}\n', encoding="utf-8")
    (marked / "state.db").write_bytes(b"precious-worktree-state")

    protected_archive_reclaim.sweep_reclaim_quarantine(reclaim_root)
    assert marker.is_file()
    assert (marked / "state.db").read_bytes() == b"precious-worktree-state"


def test_doctor_warns_about_source_side_reclaim_quarantine_entries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    cfg, src, _dest = _make_cfg(tmp_path, codec="zip", redact=True, compact_enabled=False)
    _write_rotated_session(
        src / "session-state", "src-q", updated=NOW - timedelta(days=5), cwd="C:/repo/gone",
    )
    assert engine.run_sync(cfg) == 0
    _ = capsys.readouterr()

    local_hold = src / ".session-sync-reclaim" / "hold.src-q.xyz.tmp"
    local_hold.mkdir(parents=True)
    (local_hold / "events.jsonl").write_text('{"local_late": true}\n', encoding="utf-8")

    assert engine.do_doctor(cfg) == 0
    rows = [line for line in capsys.readouterr().out.splitlines() if "session protection" in line]
    assert len(rows) == 1
    assert "source/.session-sync-reclaim/" in rows[0]


def test_linux_lease_post_acquire_stat_and_nonfinal_bak_error_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys as _sys

    from agent_logger.sync import protected_archive_reclaim

    if _sys.platform != "linux":
        pytest.skip("Linux F_SETLEASE test")
    if not protected_archive_reclaim.probe_exclusive_reclamation_supported(tmp_path):
        pytest.skip("filesystem does not support Linux F_SETLEASE")
    import fcntl as _fcntl

    # 1. Append+close between os.open and F_SETLEASE must be caught by post-lease fstat.
    staged1 = tmp_path / "staged.prelease.tmp"
    verified1 = tmp_path / "verified.prelease.tmp"
    staged1.mkdir()
    verified1.mkdir()
    ev1 = staged1 / "events.jsonl"
    ev1.write_text('{"type": "session.start"}\n', encoding="utf-8")
    st1 = ev1.lstat()
    snap1 = {"events.jsonl": (st1.st_dev, st1.st_ino, st1.st_size, st1.st_mtime_ns, st1.st_ctime_ns)}
    real_fcntl: Any = getattr(_fcntl, "fcntl")
    wrote = False

    def _append_before_lease(fd: int, op: int, arg: int = 0) -> int:
        nonlocal wrote
        if not wrote and op == getattr(_fcntl, "F_SETLEASE", -1) and arg == getattr(_fcntl, "F_WRLCK", -1):
            wrote = True
            with ev1.open("ab") as fh:
                fh.write(b'{"type":"pre-lease-append"}\n')
        return int(real_fcntl(fd, op, arg))

    monkeypatch.setattr(_fcntl, "fcntl", _append_before_lease)
    res1 = protected_archive_reclaim._commit_staged_posix_with_leases(
        staged1, verified1, snap1, ["events.jsonl"],
    )
    monkeypatch.setattr(_fcntl, "fcntl", real_fcntl)
    assert wrote and res1 == (False, True)
    assert "pre-lease-append" in (verified1 / "events.jsonl").read_text(encoding="utf-8")

    # 2. Failure on second .bak unlink (after first .bak was unlinked) preserves BOTH via fd recovery.
    staged2 = tmp_path / "staged.multi.tmp"
    verified2 = tmp_path / "verified.multi.tmp"
    staged2.mkdir()
    verified2.mkdir()
    (staged2 / "events.1.jsonl").write_text('{"seg": 1}\n', encoding="utf-8")
    (staged2 / "events.jsonl").write_text('{"seg": "head"}\n', encoding="utf-8")
    snap2 = {}
    for name in ("events.1.jsonl", "events.jsonl"):
        s = (staged2 / name).lstat()
        snap2[name] = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
    real_unlink = os.unlink

    def _fail_second_bak(path: str | os.PathLike[str]) -> None:
        p = Path(str(path))
        if p.name == "events.jsonl" and p.parent.name.endswith(".bak"):
            raise OSError("simulated second backup unlink failure")
        real_unlink(path)

    monkeypatch.setattr(os, "unlink", _fail_second_bak)
    res2 = protected_archive_reclaim._commit_staged_posix_with_leases(
        staged2, verified2, snap2, ["events.1.jsonl", "events.jsonl"],
    )
    monkeypatch.setattr(os, "unlink", real_unlink)
    assert res2 == (False, True)
    rec = tmp_path / f"hold.{staged2.name}"
    assert '{"seg": 1}' in (rec / "events.1.jsonl").read_text(encoding="utf-8")
    assert '{"seg": "head"}' in (rec / "events.jsonl").read_text(encoding="utf-8")


def test_receipt_rejects_artifact_replaced_between_promotion_and_receipt_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    settings = cfg.sync_protection
    sess = _write_rotated_session(
        src / "session-state", "late-replace", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )
    real_write_receipt = protected_archive.write_archive_receipt

    def _tamper_before_receipt(
        store: Path,
        ref: sessions.SessionRef,
        prot: protection.ProtectionSettings,
        *,
        expected_sidecars: set[str] | None = None,
        include_siblings: list[sessions.SessionRef] | None = None,
        expected_identities: dict[str, tuple[int, int, int, int]] | None = None,
    ) -> None:
        # Simulate delayed OneDrive replacement with an unredacted sidecar (new inode).
        sc = store / f"{ref.id}.workspace.yaml"
        alt = store / f".alt-{ref.id}.workspace.yaml"
        alt.write_text(f"id: {ref.id}\nsummary: {_gh()}\n", encoding="utf-8")
        os.replace(alt, sc)
        real_write_receipt(
            store,
            ref,
            prot,
            expected_sidecars=expected_sidecars,
            include_siblings=include_siblings,
            expected_identities=expected_identities,
        )

    monkeypatch.setattr(protected_archive, "write_archive_receipt", _tamper_before_receipt)
    target = LocalTarget({"path": str(dest)})
    target.protection = settings
    res = target.push_archives(cfg.compact_archive_root, "box")
    assert not res.ok
    assert not (dest / "box" / "archived" / protection.RECEIPT_DIR / "late-replace.json").exists()


def test_windows_exclusive_commit_rejects_same_size_same_mtime_replacement(
    tmp_path: Path,
) -> None:
    from agent_logger.sync import protected_archive_reclaim

    if os.name != "nt":
        pytest.skip("Windows CreateFileW identity check test")

    staged = tmp_path / "staged.winid.tmp"
    verified_dir = tmp_path / "verified.winid.tmp"
    staged.mkdir()
    verified_dir.mkdir()
    ev = staged / "events.jsonl"
    ev.write_bytes(b'{"content": "OLD-BYTES"}\n')
    st = ev.lstat()
    snap = {"events.jsonl": (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)}

    # Replace ev with a NEW inode having the EXACT same byte size and mtime!
    replacement = staged / "events.replacement.tmp"
    replacement.write_bytes(b'{"content": "NEW-BYTES"}\n')
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(replacement, ev)
    assert ev.lstat().st_size == st.st_size
    assert ev.lstat().st_mtime_ns == st.st_mtime_ns
    assert ev.lstat().st_ino != st.st_ino

    committed, mutated = protected_archive_reclaim._commit_staged_windows(
        staged, verified_dir, snap, ["events.jsonl"],
    )
    assert (committed, mutated) == (False, True)
    assert ev.is_file()
    assert b"NEW-BYTES" in ev.read_bytes()


def test_local_reclamation_aborts_if_archive_disappears_during_disposal_prep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _reclaim_supported(tmp_path):
        pytest.skip("exclusive reclamation unsupported on this filesystem")
    from agent_logger.sync import protected_archive_reclaim
    from agent_logger.sync.worktree_state_preservation import (
        require_disposable_tree as real_disposable,
    )

    cfg, src, _dest = _make_cfg(tmp_path, codec="zip", redact=False)
    live = _write_rotated_session(
        src / "session-state", "local-arc-gone", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    removed_once = False

    def _delete_archive_on_prep(path: Path) -> None:
        nonlocal removed_once
        real_disposable(path)
        arc = cfg.compact_archive_root / "local-arc-gone.zip"
        if not removed_once and arc.is_file():
            removed_once = True
            arc.unlink()

    monkeypatch.setattr(protected_archive_reclaim, "require_disposable_tree", _delete_archive_on_prep)
    with pytest.raises(protected_archive.ProtectedArchiveError, match="changed before reclamation"):
        compact_mod.compact_session(
            sessions.SessionRef("local-arc-gone", "live", live),
            cfg.compact_archive_root,
            codec="zip",
            reclaim=True,
            protection=cfg.sync_protection,
        )
    assert removed_once and live.is_dir()


def test_reconcile_hub_without_redaction_requires_valid_receipt_after_sidecar_failure(
    tmp_path: Path,
) -> None:
    cfg, _src, dest = _make_cfg(tmp_path, codec="zip", redact=False)
    hub_state = dest / "box" / "session-state"
    hub_archived = dest / "box" / "archived"
    live = _write_rotated_session(
        hub_state, "stale-sc-norec", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        live, hub_archived, codec="zip", protection=cfg.sync_protection,
    )
    # Simulate stale sidecar mismatching the receipt (e.g. failed sidecar replacement).
    (hub_archived / "stale-sc-norec.workspace.yaml").write_text(
        "id: stale-sc-norec\nsummary: stale-old-metadata\n", encoding="utf-8",
    )
    target = LocalTarget({"path": str(dest)})
    target.protection = cfg.sync_protection
    assert target.reconcile_hub("box") == 0
    assert live.is_dir()


def test_warm_push_archives_detects_divergent_destination_sibling(tmp_path: Path) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=True)
    settings = cfg.sync_protection
    sess = _write_rotated_session(
        src / "session-state", "warm-div", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )
    target = LocalTarget({"path": str(dest)})
    target.protection = settings
    assert target.push_archives(cfg.compact_archive_root, "box").ok

    # Simulate OneDrive delivering a divergent same-ID tar.gz alongside the receipted hub ZIP.
    other = _write_rotated_session(
        tmp_path / "other" / "session-state", "warm-div", updated=NOW - timedelta(days=50), cwd="C:/repo/other",
    )
    sessions.get_codec("targz").archive_dir(other, dest / "box" / "archived" / "warm-div.tar.gz")

    res = target.push_archives(cfg.compact_archive_root, "box")
    assert not res.ok
    assert "divergent destination archive representation" in res.detail


def test_linux_reclamation_preserves_permissions_on_external_hard_link(tmp_path: Path) -> None:
    import stat as _stat
    import sys as _sys

    from agent_logger.sync import protected_archive_reclaim

    if _sys.platform != "linux":
        pytest.skip("Linux external hardlink fchmod test")
    if not protected_archive_reclaim.probe_exclusive_reclamation_supported(tmp_path):
        pytest.skip("filesystem does not support Linux F_SETLEASE")

    staged = tmp_path / "staged.hlink.tmp"
    verified_dir = tmp_path / "verified.hlink.tmp"
    staged.mkdir()
    verified_dir.mkdir()
    ev = staged / "events.jsonl"
    ev.write_text('{"type": "session.start"}\n', encoding="utf-8")
    os.chmod(ev, 0o640)
    external = tmp_path / "external-hardlink.jsonl"
    os.link(ev, external)
    st = ev.lstat()
    snap = {"events.jsonl": (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)}

    result = protected_archive_reclaim._commit_staged_posix_with_leases(
        staged, verified_dir, snap, ["events.jsonl"],
    )
    assert result == (False, True)
    assert _stat.S_IMODE(external.stat().st_mode) == 0o640


def test_local_reclamation_rejects_archive_replaced_between_builder_return_and_reclaim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not _reclaim_supported(tmp_path):
        pytest.skip("exclusive reclamation unsupported on this filesystem")
    cfg, src, _dest = _make_cfg(tmp_path, codec="zip", redact=False)
    live = _write_rotated_session(
        src / "session-state", "post-build-swap", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    older_live = _write_rotated_session(
        tmp_path / "older" / "session-state",
        "post-build-swap",
        updated=NOW - timedelta(days=80),
        cwd="C:/repo/older",
    )
    older_arc = tmp_path / "older.zip"
    sessions.get_codec("zip").archive_dir(older_live, older_arc)

    real_builder = protected_archive._archive_protected_session_with_snapshot
    swapped = False

    def _swap_after_builder(
        session_dir: Path,
        store: Path,
        *,
        codec: str,
        protection: protection.ProtectionSettings,
    ) -> tuple[sessions.SessionRef, protected_archive.SourceSnapshot, tuple[int, int, int, int, int]]:
        nonlocal swapped
        ref, snap, arc_rev = real_builder(session_dir, store, codec=codec, protection=protection)
        if not swapped:
            swapped = True
            os.replace(older_arc, ref.path)
        return ref, snap, arc_rev

    monkeypatch.setattr(protected_archive, "_archive_protected_session_with_snapshot", _swap_after_builder)
    with pytest.raises(protected_archive.ProtectedArchiveError, match="verified archive changed"):
        compact_mod.compact_session(
            sessions.SessionRef("post-build-swap", "live", live),
            cfg.compact_archive_root,
            codec="zip",
            reclaim=True,
            protection=cfg.sync_protection,
        )
    assert swapped and live.is_dir()


def test_push_unreceipted_archive_without_redaction_rejects_stale_or_orphan_sidecars(
    tmp_path: Path,
) -> None:
    cfg, src, dest = _make_cfg(tmp_path, codec="zip", redact=False)
    settings = cfg.sync_protection
    sess = _write_rotated_session(
        src / "session-state", "stale-unrec", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    protected_archive.archive_protected_session(
        sess, cfg.compact_archive_root, codec="zip", protection=settings,
    )
    protected_archive.forget_archive_receipt(cfg.compact_archive_root, "stale-unrec")

    # 1. Stale workspace.yaml sidecar whose bytes diverge from archived workspace.yaml.
    sc = cfg.compact_archive_root / "stale-unrec.workspace.yaml"
    original_sc = sc.read_bytes()
    sc.write_text("id: stale-unrec\nsummary: stale-wrong-metadata\n", encoding="utf-8")

    target = LocalTarget({"path": str(dest)})
    target.protection = settings
    res = target.push_archives(cfg.compact_archive_root, "box")
    assert res.ok and res.file_count == 0
    assert not (dest / "box" / "archived" / "stale-unrec.zip").exists()
    assert not (dest / "box" / "archived" / protection.RECEIPT_DIR / "stale-unrec.json").exists()

    # 2. Restore exact workspace.yaml, but add an orphan review-annotations.json sidecar
    # that is not present inside the archive.
    sc.write_bytes(original_sc)
    orphan = cfg.compact_archive_root / "stale-unrec.review-annotations.json"
    orphan.write_text('{"orphan": true}\n', encoding="utf-8")
    res2 = target.push_archives(cfg.compact_archive_root, "box")
    assert res2.ok and res2.file_count == 0
    assert not (dest / "box" / "archived" / "stale-unrec.zip").exists()

    # 3. Once the orphan sidecar is removed, the matching unreceipted archive pushes cleanly.
    orphan.unlink()
    res3 = target.push_archives(cfg.compact_archive_root, "box")
    assert res3.ok and res3.file_count >= 1
    assert (dest / "box" / "archived" / "stale-unrec.zip").is_file()


def test_atomic_replace_regular_preserves_readonly_on_external_hard_link(
    tmp_path: Path,
) -> None:
    import stat as _stat
    import sys as _sys

    from agent_logger.sync.protected_archive_receipts import _atomic_replace_regular

    dst = tmp_path / "receipt.json"
    src = tmp_path / "receipt.tmp"
    external = tmp_path / "external-copy.json"
    dst.write_text('{"v": 1}\n', encoding="utf-8")
    src.write_text('{"v": 2}\n', encoding="utf-8")
    os.link(dst, external)
    os.chmod(dst, 0o444)
    try:
        if _sys.platform == "win32":
            with pytest.raises(OSError):
                _atomic_replace_regular(src, dst)
        else:
            _atomic_replace_regular(src, dst)
            assert dst.read_text(encoding="utf-8") == '{"v": 2}\n'
        assert not (external.stat().st_mode & _stat.S_IWUSR)
        if _sys.platform != "win32":
            assert _stat.S_IMODE(external.stat().st_mode) == 0o444
    finally:
        for p in (external, dst):
            if p.exists():
                os.chmod(p, 0o644)


def test_full_reclamation_preserves_readonly_on_external_hard_links(
    tmp_path: Path,
) -> None:
    import stat as _stat
    import sys as _sys

    if not _reclaim_supported(tmp_path):
        pytest.skip("exclusive reclamation unsupported on this filesystem")
    cfg, src, _dest = _make_cfg(tmp_path, codec="zip", redact=False)
    live = _write_rotated_session(
        src / "session-state", "ro-hlink", updated=NOW - timedelta(days=50), cwd="C:/repo/gone",
    )
    extra = live / "files" / "shared.txt"
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text("non-essential shared\n", encoding="utf-8")

    ext_essential = tmp_path / "ext-events.jsonl"
    ext_nonessential = tmp_path / "ext-shared.txt"
    os.link(live / "events.jsonl", ext_essential)
    os.link(extra, ext_nonessential)
    os.chmod(live / "events.jsonl", 0o444)
    os.chmod(extra, 0o444)
    try:
        with pytest.raises(protected_archive.ProtectedArchiveError):
            compact_mod.compact_session(
                sessions.SessionRef("ro-hlink", "live", live),
                cfg.compact_archive_root,
                codec="zip",
                reclaim=True,
                protection=cfg.sync_protection,
            )
        assert not (ext_essential.stat().st_mode & _stat.S_IWUSR)
        assert not (ext_nonessential.stat().st_mode & _stat.S_IWUSR)
        if _sys.platform != "win32":
            assert _stat.S_IMODE(ext_essential.stat().st_mode) == 0o444
            assert _stat.S_IMODE(ext_nonessential.stat().st_mode) == 0o444
    finally:
        for p in (ext_essential, ext_nonessential, live / "events.jsonl", extra):
            if p.exists():
                os.chmod(p, 0o644)


