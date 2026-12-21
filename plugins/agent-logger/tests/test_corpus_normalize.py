"""Tests for historical corpus parity, read-only audit, and safe normalization."""

from __future__ import annotations

import io
import json
import os
import tarfile
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from agent_logger import sessions
from agent_logger.__main__ import main as cli_main
from agent_logger.analytics import analyze_session
from agent_logger.analytics_daily import compile_daily_analytics
from agent_logger.analytics_report import build_report, render_markdown_report
from agent_logger.corpus_normalize import (
    CORPUS_AUDIT_SCHEMA,
    CORPUS_NORMALIZE_SCHEMA,
    audit_corpus,
    normalize_corpus,
)
from agent_logger.sync.worktree_state_namespace import _MARKER as WORKTREE_STATE_MARKER


def _write_jsonl(path: Path, events: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")


def _sample_events(
    session_id: str, *, legacy_assistant_usage: bool = False
) -> list[dict[str, Any]]:
    usage_event: dict[str, Any]
    if legacy_assistant_usage:
        usage_event = {
            "type": "assistant.usage",
            "timestamp": "2026-12-10T10:00:05Z",
            "data": {
                "apiCallId": f"call-{session_id}",
                "model": "model-legacy",
                "inputTokens": 2000,
                "outputTokens": 400,
                "duration": 1500,
            },
        }
    else:
        usage_event = {
            "type": "session.usage_record",
            "timestamp": "2026-12-15T10:00:05Z",
            "data": {
                "usage": {
                    "apiCallId": f"call-{session_id}",
                    "model": "model-alpha",
                    "inputTokens": 4000,
                    "cacheReadTokens": 1000,
                    "outputTokens": 500,
                    "duration": 2000,
                    "copilotUsage": {
                        "totalNanoAiu": 1_500_000,
                        "tokenDetails": [
                            {"tokenType": "input", "tokenCount": 3000},
                            {"tokenType": "cache_read", "tokenCount": 1000},
                            {"tokenType": "output", "tokenCount": 500},
                        ],
                    },
                }
            },
        }
    return [
        {
            "type": "session.start",
            "timestamp": "2026-12-15T10:00:00Z",
            "data": {
                "sessionId": session_id,
                "startTime": "2026-12-15T10:00:00Z",
                "selectedModel": "model-alpha",
            },
        },
        {
            "type": "user.message",
            "timestamp": "2026-12-15T10:00:01Z",
            "data": {"content": "hi"},
        },
        {
            "type": "assistant.turn_start",
            "timestamp": "2026-12-15T10:00:01Z",
            "data": {"turnId": "t1"},
        },
        usage_event,
        {
            "type": "assistant.turn_end",
            "timestamp": "2026-12-15T10:00:06Z",
            "data": {"turnId": "t1"},
        },
    ]


def _make_live_session(
    state_root: Path,
    session_id: str,
    events: list[dict[str, Any]],
    *,
    workspace_summary: str = "demo",
    origin: dict[str, Any] | None = None,
    age_hours: float = 72.0,
    extra_files: dict[str, str] | None = None,
) -> Path:
    sdir = state_root / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    _write_jsonl(sdir / "events.jsonl", events)
    (sdir / "workspace.yaml").write_text(
        f"id: {session_id}\nsummary: {workspace_summary}\n", encoding="utf-8"
    )
    if origin is not None:
        (sdir / "origin.json").write_text(json.dumps(origin), encoding="utf-8")
    for rel, content in (extra_files or {}).items():
        p = sdir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
    _set_tree_age(sdir, age_hours=age_hours)
    return sdir


def _set_tree_age(path: Path, *, age_hours: float) -> None:
    ts = time.time() - age_hours * 3600.0
    if path.is_file():
        os.utime(path, (ts, ts))
        return
    for root, dirs, files in os.walk(path, topdown=False):
        r = Path(root)
        for name in files:
            os.utime(r / name, (ts, ts))
        for name in dirs:
            os.utime(r / name, (ts, ts))
    os.utime(path, (ts, ts))


def _make_wrapped_zip(dest: Path, session_id: str, files: dict[str, bytes]) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files.items():
            zf.writestr(f"{session_id}/{rel}", data)


def _make_wrapped_targz(dest: Path, session_id: str, files: dict[str, bytes]) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tf:
        for rel, data in files.items():
            info = tarfile.TarInfo(name=f"{session_id}/{rel}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


def test_multiformat_analytics_provenance_and_report_coverage(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"

    # 1. Flat host: live rotated chain (complete) + broken chain + tar.gz + zip
    host_a = corpus / "host-a"
    ss_a = host_a / "session-state"
    arc_a = host_a / "archived"

    # Complete rotated chain (events.1.jsonl + events.jsonl)
    rot_dir = ss_a / "sess-rot-ok"
    rot_dir.mkdir(parents=True)
    _write_jsonl(
        rot_dir / "events.1.jsonl",
        [_sample_events("sess-rot-ok")[0], _sample_events("sess-rot-ok")[1]],
    )
    _write_jsonl(
        rot_dir / "events.jsonl",
        [
            {"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}},
            *_sample_events("sess-rot-ok")[2:],
        ],
    )
    (rot_dir / "workspace.yaml").write_text("id: sess-rot-ok\n", encoding="utf-8")

    # Broken rotated chain (links to missing events.1.jsonl)
    brk_dir = ss_a / "sess-rot-broken"
    brk_dir.mkdir(parents=True)
    _write_jsonl(
        brk_dir / "events.jsonl",
        [
            {"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}},
            *_sample_events("sess-rot-broken")[2:],
        ],
    )
    (brk_dir / "workspace.yaml").write_text("id: sess-rot-broken\n", encoding="utf-8")

    # Cold .tar.gz archive (legacy assistant.usage schema era)
    tmp_src = tmp_path / "_stage_tar"
    s_tar = _make_live_session(
        tmp_src, "sess-tar", _sample_events("sess-tar", legacy_assistant_usage=True)
    )
    sessions.archive_session(s_tar, arc_a, codec="targz")

    # Cold .zip archive
    s_zip = _make_live_session(tmp_src, "sess-zip", _sample_events("sess-zip"))
    sessions.archive_session(s_zip, arc_a, codec="zip")

    # 2. Legacy .codespaces source
    cs_ss = corpus / ".codespaces" / "demo-cs-123" / "session-state"
    _make_live_session(cs_ss, "sess-cs", _sample_events("sess-cs"))

    # 3. Container rescue source
    ctr_ss = corpus / "host-a.containers" / "dev-ctr" / "session-state"
    _make_live_session(ctr_ss, "sess-ctr", _sample_events("sess-ctr"))

    out_dir = tmp_path / "analytics"
    summary = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus)
    assert summary["errors"] == []
    assert summary["sessions_included"] == 6

    idx = json.loads((out_dir / "rollups" / "sessions-index.json").read_text(encoding="utf-8"))
    by_id = {row["session_id"]: row for row in idx["sessions"]}

    assert by_id["sess-rot-ok"]["provenance"]["journal_segments"] == 2
    assert by_id["sess-rot-ok"]["provenance"]["journal_chain_complete"] is True
    assert by_id["sess-rot-ok"]["provenance"]["source_layout"] == "flat"
    assert by_id["sess-rot-ok"]["provenance"]["venue_kind"] == "machine"

    rot_broken_prov = by_id["sess-rot-broken"]["provenance"]
    assert rot_broken_prov["journal_chain_complete"] is False
    assert rot_broken_prov["missing_journal_predecessor"] == "events.1.jsonl"

    assert by_id["sess-tar"]["provenance"]["storage_kind"] == "archive"
    assert by_id["sess-tar"]["provenance"]["archive_codec"] == "targz"
    assert by_id["sess-tar"]["provenance"]["schema_era"] == "assistant-usage"

    assert by_id["sess-zip"]["provenance"]["storage_kind"] == "archive"
    assert by_id["sess-zip"]["provenance"]["archive_codec"] == "zip"
    assert by_id["sess-zip"]["provenance"]["schema_era"] == "usage-record"

    assert by_id["sess-cs"]["provenance"]["source_layout"] == "codespace"
    assert by_id["sess-cs"]["provenance"]["venue_kind"] == "codespace"

    assert by_id["sess-ctr"]["provenance"]["source_layout"] == "container"
    assert by_id["sess-ctr"]["provenance"]["venue_kind"] == "container"

    report = build_report(out_dir)
    cov = report["coverage"]
    assert cov["by_storage_kind"] == {"archive": 2, "live": 4}
    assert cov["by_archive_codec"] == {"targz": 1, "zip": 1}
    assert cov["by_source_layout"] == {"codespace": 1, "container": 1, "flat": 4}
    assert cov["rotated_sessions"] == 1
    assert cov["broken_journal_chains"] == 1

    md = render_markdown_report(report)
    assert "## Corpus Coverage & Provenance" in md
    assert "Broken journal chains:** 1" in md


def test_audit_and_normalize_dry_run_apply_and_idempotency(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-a"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Identical settled overlap (live + tar.gz)
    s_same = _make_live_session(ss, "sess-same", _sample_events("sess-same"), age_hours=72)
    sessions.archive_session(s_same, arc, codec="targz")
    _set_tree_age(s_same, age_hours=72)

    # 2. Divergent overlap (live has extra turn not in archive) -> must NEVER be retired
    s_div = _make_live_session(ss, "sess-div", _sample_events("sess-div"), age_hours=72)
    sessions.archive_session(s_div, arc, codec="targz")
    with (s_div / "events.jsonl").open("a", encoding="utf-8") as fh:
        extra_ev = {
            "type": "user.message",
            "timestamp": "2026-12-16T00:00:00Z",
            "data": {"content": "more"},
        }
        fh.write(json.dumps(extra_ev) + "\n")
    _set_tree_age(s_div, age_hours=72)

    # 3. Missing archive sidecars (delete workspace.yaml sidecar after archiving)
    stage = tmp_path / "_stage"
    s_sc = _make_live_session(
        stage, "sess-missing-sc", _sample_events("sess-missing-sc"), origin={"machine": "host-a"}
    )
    sessions.archive_session(s_sc, arc, codec="targz")
    (arc / "sess-missing-sc.workspace.yaml").unlink()
    (arc / "sess-missing-sc.origin.json").unlink()

    # 4. Orphan sidecar (no archive file)
    orphan_sc = arc / "sess-gone.workspace.yaml"
    orphan_sc.write_text("id: sess-gone\n", encoding="utf-8")
    _set_tree_age(orphan_sc, age_hours=72)

    # 5. Wrapped legacy .zip and .tar.gz archives (leading <id>/ directory)
    ev_bytes = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-zip")).encode() + b"\n"
    _make_wrapped_zip(
        arc / "sess-wrap-zip.zip",
        "sess-wrap-zip",
        {"events.jsonl": ev_bytes, "workspace.yaml": b"id: sess-wrap-zip\n"},
    )
    ev_tar_bytes = (
        "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-tar")).encode() + b"\n"
    )
    _make_wrapped_targz(
        arc / "sess-wrap-tar.tar.gz",
        "sess-wrap-tar",
        {"events.jsonl": ev_tar_bytes, "workspace.yaml": b"id: sess-wrap-tar\n"},
    )

    # 6. Housekeeping dir inside session-state/
    hk = ss / ".agent-worktrees-locks"
    hk.mkdir(parents=True)
    (hk / "abc.lock").write_text("", encoding="utf-8")
    _set_tree_age(hk, age_hours=72)

    # 7. Evidence-only live dir (no events.jsonl, has usage-evidence.json) -> preserved
    ev_only = ss / "sess-ev-only"
    ev_only.mkdir(parents=True)
    ev_payload = {
        "records": [
            {"source": "session-store", "values": {"model": "m", "input_tokens": 100}}
        ]
    }
    (ev_only / "usage-evidence.json").write_text(json.dumps(ev_payload), encoding="utf-8")

    # 8. Legacy .codespaces namespace + leftover replacement dir
    (host / ".session-sync-replacement").mkdir()
    _make_live_session(
        corpus / ".codespaces" / "old-cs" / "session-state",
        "sess-old-cs",
        _sample_events("sess-old-cs"),
    )

    # Audit is strictly read-only
    audit = audit_corpus(corpus)
    assert audit["schema"] == CORPUS_AUDIT_SCHEMA
    fc = audit["finding_counts"]
    assert fc["live_archive_overlap_identical"] == 1
    assert fc["live_archive_overlap_divergent"] == 1
    assert fc["missing_archive_sidecar"] == 1
    assert fc["orphan_archive_sidecar"] == 1
    assert fc["wrapped_archive"] == 2
    assert fc["housekeeping_dir_in_session_state"] == 1
    assert fc["evidence_only_session"] == 1
    assert fc["leftover_replacement_dir"] == 1
    assert fc["legacy_codespace_namespace"] == 1

    # Dry-run mutates nothing and creates no journal
    dry = normalize_corpus(corpus, apply=False)
    assert dry["schema"] == CORPUS_NORMALIZE_SCHEMA
    assert dry["mode"] == "dry-run"
    assert dry["journal_path"] is None
    assert dry["outcome_counts"] == {"planned": 6}
    assert s_same.exists()
    assert orphan_sc.exists()
    assert hk.exists()
    assert not (corpus / ".corpus-normalize-journal.jsonl").exists()

    # Apply executes all 6 safe normalizations
    applied = normalize_corpus(corpus, apply=True)
    assert applied["mode"] == "apply"
    assert applied["outcome_counts"] == {"applied": 6}
    assert not s_same.exists()
    assert (arc / "sess-same.tar.gz").is_file()
    assert s_div.exists()  # divergent overlap strictly preserved!
    assert ev_only.exists()  # evidence-only dir preserved!
    assert not orphan_sc.exists()
    assert not hk.exists()
    assert (arc / "sess-missing-sc.workspace.yaml").is_file()
    assert (arc / "sess-missing-sc.origin.json").is_file()
    assert (arc / "sess-wrap-zip.workspace.yaml").is_file()
    assert (arc / "sess-wrap-tar.workspace.yaml").is_file()

    # Repacked archives are now canonical and readable by analyze_session()
    doc_zip = analyze_session(arc / "sess-wrap-zip.zip")
    assert doc_zip["session_id"] == "sess-wrap-zip"
    assert doc_zip["usage"]["totals"]["calls"] == 1
    doc_tar = analyze_session(arc / "sess-wrap-tar.tar.gz")
    assert doc_tar["session_id"] == "sess-wrap-tar"
    assert doc_tar["usage"]["totals"]["calls"] == 1

    # Journal recorded all 6 applied actions
    journal_text = (corpus / ".corpus-normalize-journal.jsonl").read_text(encoding="utf-8")
    journal_lines = [json.loads(line) for line in journal_text.splitlines() if line.strip()]
    assert len(journal_lines) == 6
    assert all(entry["outcome"] == "applied" for entry in journal_lines)

    # Idempotency: re-running apply finds zero remaining actionable operations
    second = normalize_corpus(corpus, apply=True)
    assert second["operations"] == []
    assert second["outcome_counts"] == {}


def test_normalize_retains_active_locked_and_mutated_sources(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-b"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Recent (unsettled) live overlap -> retained
    s_recent = _make_live_session(ss, "sess-recent", _sample_events("sess-recent"), age_hours=0.1)
    sessions.archive_session(s_recent, arc, codec="targz")
    _set_tree_age(s_recent, age_hours=0.1)

    # 2. Live overlap carrying inuse.<pid>.lock -> retained by default
    s_locked = _make_live_session(
        ss,
        "sess-locked",
        _sample_events("sess-locked"),
        age_hours=72,
        extra_files={"inuse.12345.lock": "12345"},
    )
    sessions.archive_session(s_locked, arc, codec="targz")
    _set_tree_age(s_locked, age_hours=72)

    # 3. Live overlap that receives a rotated segment during staging -> aborted!
    s_race = _make_live_session(ss, "sess-race", _sample_events("sess-race"), age_hours=72)
    sessions.archive_session(s_race, arc, codec="targz")
    _set_tree_age(s_race, age_hours=72)

    # 4. Wrapped archive that mutates during staging -> aborted without clobbering!
    ev_bytes = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-race")).encode() + b"\n"
    wrap_arc = arc / "sess-wrap-race.zip"
    _make_wrapped_zip(wrap_arc, "sess-wrap-race", {"events.jsonl": ev_bytes})

    def _mutate_during_staging(action: str, target: Path) -> None:
        if action == "retire_identical_live_overlap" and target.name == "sess-race":
            (target / "events.1.jsonl").write_text('{"type":"late"}\n', encoding="utf-8")
        elif action == "repack_wrapped_archive" and target == wrap_arc:
            new_ts = target.stat().st_mtime + 10.0
            os.utime(target, (new_ts, new_ts))

    res = normalize_corpus(
        corpus,
        apply=True,
        min_settle_hours=24.0,
        ignore_stale_locks=False,
        on_before_retire=_mutate_during_staging,
    )
    outcomes = {(op["session_id"], op["action"]): op["outcome"] for op in res["operations"]}
    assert outcomes[("sess-recent", "retire_identical_live_overlap")] == "skipped_not_settled"
    assert outcomes[("sess-locked", "retire_identical_live_overlap")] == "skipped_not_settled"
    assert outcomes[("sess-race", "retire_identical_live_overlap")] == "skipped_source_changed"
    assert outcomes[("sess-wrap-race", "repack_wrapped_archive")] == "skipped_source_changed"

    # All four sources remain intact on disk
    assert s_recent.exists()
    assert s_locked.exists()
    assert s_race.exists()
    assert (s_race / "events.1.jsonl").is_file()
    assert wrap_arc.is_file()
    # Temp repack file was cleaned up
    assert not list(arc.glob(".*.repack.*.tmp"))


def test_normalize_refuses_worktree_state_protected_directories(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-c"
    ss = host / "session-state"
    arc = host / "archived"

    s_wt = _make_live_session(
        ss,
        "sess-wt",
        _sample_events("sess-wt"),
        age_hours=72,
        extra_files={WORKTREE_STATE_MARKER: '{"schema_version": 1}'},
    )
    # Archive only the ordinary session files, then put marker in live dir
    s_wt_marker = s_wt / WORKTREE_STATE_MARKER
    s_wt_marker.unlink()
    sessions.archive_session(s_wt, arc, codec="targz")
    s_wt_marker.write_text('{"schema_version": 1}', encoding="utf-8")
    _set_tree_age(s_wt, age_hours=72)

    hk = ss / ".agent-worktrees-tmp"
    hk.mkdir(parents=True)
    (hk / WORKTREE_STATE_MARKER).write_text('{"schema_version": 1}', encoding="utf-8")
    _set_tree_age(hk, age_hours=72)

    res = normalize_corpus(corpus, apply=True)
    assert s_wt.exists()
    assert hk.exists()
    hk_ops = [op for op in res["operations"] if op["action"] == "prune_housekeeping_dirs"]
    assert hk_ops and hk_ops[0]["outcome"] == "skipped_worktree_state_protected"


def test_cli_corpus_audit_and_normalize(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    corpus = tmp_path / "corpus"
    ss = corpus / "host-cli" / "session-state"
    hk = ss / ".session-operation-locks"
    hk.mkdir(parents=True)
    (hk / "x.lock").write_text("", encoding="utf-8")
    _set_tree_age(hk, age_hours=48)

    rc = cli_main(["corpus", "audit", "--root", str(corpus)])
    assert rc == 0
    audit_out = json.loads(capsys.readouterr().out)
    assert audit_out["finding_counts"]["housekeeping_dir_in_session_state"] == 1

    rc_dry = cli_main(["corpus", "normalize", "--root", str(corpus)])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["mode"] == "dry-run"
    assert hk.exists()

    rc_apply = cli_main(["corpus", "normalize", "--root", str(corpus), "--apply"])
    assert rc_apply == 0
    apply_out = json.loads(capsys.readouterr().out)
    assert apply_out["outcome_counts"] == {"applied": 1}
    assert not hk.exists()
