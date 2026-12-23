"""Tests for historical corpus provenance, wrapped-archive read parity, and read-only audit."""

from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from agent_logger import (
    analytics_archive_io,
    analytics_daily,
    analytics_io,
    session_codecs,
    sessions,
)
from agent_logger.__main__ import main as cli_main
from agent_logger.analytics import analyze_session
from agent_logger.analytics_daily import compile_daily_analytics
from agent_logger.analytics_report import build_report, render_markdown_report
from agent_logger.corpus_audit import CORPUS_AUDIT_SCHEMA, audit_corpus
from agent_logger.journal_chain import inspect_journal_chain, iter_history_lines_with_status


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


def _make_wrapped_zip(
    dest: Path, session_id: str, files: dict[str, bytes], *, age_hours: float = 72.0
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files.items():
            zf.writestr(f"{session_id}/{rel}", data)
    _set_tree_age(dest, age_hours=age_hours)


def _make_wrapped_targz(
    dest: Path,
    session_id: str,
    files: dict[str, bytes],
    *,
    age_hours: float = 72.0,
    include_dir_header: bool = False,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tf:
        if include_dir_header:
            dinfo = tarfile.TarInfo(name=session_id)
            dinfo.type = tarfile.DIRTYPE
            tf.addfile(dinfo)
        for rel, data in files.items():
            info = tarfile.TarInfo(name=f"{session_id}/{rel}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    _set_tree_age(dest, age_hours=age_hours)


def test_multiformat_analytics_provenance_cycles_and_coverage(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"

    # 1. Unmarked flat host -> venue_kind MUST be "unknown" (never guessed)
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

    # Broken rotated chain (links to missing events.1.jsonl) -> rotated AND incomplete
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

    # Cyclic / self-linking journal chain (events.1.jsonl -> events.1.jsonl) -> incomplete
    cyc_dir = ss_a / "sess-rot-cycle"
    cyc_dir.mkdir(parents=True)
    _write_jsonl(
        cyc_dir / "events.1.jsonl",
        [
            {"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}},
            _sample_events("sess-rot-cycle")[0],
        ],
    )
    _write_jsonl(
        cyc_dir / "events.jsonl",
        [
            {"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}},
            *_sample_events("sess-rot-cycle")[2:],
        ],
    )
    (cyc_dir / "workspace.yaml").write_text("id: sess-rot-cycle\n", encoding="utf-8")

    # Cold .tar.gz archive (legacy assistant.usage schema era)
    tmp_src = tmp_path / "_stage_tar"
    s_tar = _make_live_session(
        tmp_src, "sess-tar", _sample_events("sess-tar", legacy_assistant_usage=True)
    )
    sessions.archive_session(s_tar, arc_a, codec="targz")

    # Cold .zip archive
    s_zip = _make_live_session(tmp_src, "sess-zip", _sample_events("sess-zip"))
    sessions.archive_session(s_zip, arc_a, codec="zip")

    # 2. Marked flat host (.archive-source.json) -> venue_kind == "machine"
    host_m = corpus / "host-marked"
    (host_m / "session-state").mkdir(parents=True)
    (host_m / ".archive-source.json").write_text(
        json.dumps({
            "schema_version": 1,
            "venue_kind": "machine",
            "provider": "local",
            "host": "host-marked",
        }),
        encoding="utf-8",
    )
    _make_live_session(host_m / "session-state", "sess-marked", _sample_events("sess-marked"))

    # 3. Legacy .codespaces source
    cs_ss = corpus / ".codespaces" / "demo-cs-123" / "session-state"
    _make_live_session(cs_ss, "sess-cs", _sample_events("sess-cs"))

    # 4. Container rescue source
    ctr_ss = corpus / "host-a.containers" / "dev-ctr" / "session-state"
    _make_live_session(ctr_ss, "sess-ctr", _sample_events("sess-ctr"))

    out_dir = tmp_path / "analytics"
    summary = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus)
    assert summary["errors"] == []
    assert summary["sessions_included"] == 8

    idx_path = out_dir / "rollups" / "sessions-index.json"
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    by_id = {row["session_id"]: row for row in idx["sessions"]}

    assert by_id["sess-rot-ok"]["provenance"]["journal_segments"] == 2
    assert by_id["sess-rot-ok"]["provenance"]["journal_chain_complete"] is True
    assert by_id["sess-rot-ok"]["provenance"]["journal_rotated"] is True
    assert by_id["sess-rot-ok"]["provenance"]["source_layout"] == "flat"
    assert by_id["sess-rot-ok"]["provenance"]["venue_kind"] == "unknown"

    assert by_id["sess-marked"]["provenance"]["venue_kind"] == "machine"

    rot_broken = by_id["sess-rot-broken"]["provenance"]
    assert rot_broken["journal_chain_complete"] is False
    assert rot_broken["journal_rotated"] is True
    assert rot_broken["missing_journal_predecessor"] == "events.1.jsonl"

    rot_cycle = by_id["sess-rot-cycle"]["provenance"]
    assert rot_cycle["journal_chain_complete"] is False
    assert rot_cycle["invalid_journal_predecessor"] == "events.1.jsonl"
    assert rot_cycle["missing_journal_predecessor"] is None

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

    # Inject one legacy index row without provenance to verify unknown_journal_status reporting
    legacy_row = dict(by_id["sess-marked"])
    legacy_row["session_id"] = "sess-legacy-row"
    legacy_row.pop("provenance", None)
    idx["sessions"].append(legacy_row)
    idx_path.write_text(json.dumps(idx), encoding="utf-8")

    report = build_report(out_dir)
    cov = report["coverage"]
    assert cov["by_storage_kind"] == {"archive": 2, "live": 6, "unknown": 1}
    assert cov["by_archive_codec"] == {"targz": 1, "zip": 1}
    assert cov["rotated_sessions"] == 3  # ok + broken + cycle all declared rotation
    assert cov["broken_journal_chains"] == 2  # missing + cycle
    assert cov["unknown_journal_status"] == 1

    md = render_markdown_report(report)
    assert "## Corpus Coverage & Provenance" in md
    assert "**Archive codecs:** targz=1, zip=1" in md
    assert "**Venues:**" in md
    assert "machine=1" in md
    assert "Broken journal chains:** 2" in md
    assert "Unknown journal status:** 1" in md


def test_wrapped_archives_readable_by_analytics(tmp_path: Path) -> None:
    arc_dir = tmp_path / "archived"
    ev_zip = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-z")).encode() + b"\n"
    ws_zip = b"id: sess-wrap-z\nrepository: acme/wrapped-repo\nbranch: feat/wrap\n"
    org_zip = json.dumps({"machine": "wrapped-host"}).encode()
    zip_path = arc_dir / "sess-wrap-z.zip"
    _make_wrapped_zip(
        zip_path,
        "sess-wrap-z",
        {"events.jsonl": ev_zip, "workspace.yaml": ws_zip, "origin.json": org_zip},
    )

    ev_tar = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-t")).encode() + b"\n"
    ws_tar = b"id: sess-wrap-t\nrepository: acme/wrapped-tar\n"
    tar_path = arc_dir / "sess-wrap-t.tar.gz"
    _make_wrapped_targz(
        tar_path, "sess-wrap-t", {"events.jsonl": ev_tar, "workspace.yaml": ws_tar}
    )

    doc_z = analyze_session(zip_path)
    doc_t = analyze_session(tar_path)
    assert doc_z["usage"]["totals"]["calls"] == 1
    assert doc_z["usage"]["totals"]["total_tokens"] == 4500
    assert doc_z["repository"] == "acme/wrapped-repo"
    assert doc_z["machine"] == "wrapped-host"
    assert doc_z["branch"] == "feat/wrap"
    assert doc_z["provenance"]["journal_segments"] == 1
    assert doc_t["usage"]["totals"]["calls"] == 1
    assert doc_t["repository"] == "acme/wrapped-tar"


def test_since_cutoff_pruning_and_malformed_journal_link_redaction(tmp_path: Path) -> None:
    ss = tmp_path / "session-state"

    # 1. Existing old rotated segment pruned by --since must be unknown, NOT broken
    pruned_dir = ss / "sess-pruned"
    pruned_dir.mkdir(parents=True)
    _write_jsonl(pruned_dir / "events.1.jsonl", [_sample_events("sess-pruned")[0]])
    _set_tree_age(pruned_dir / "events.1.jsonl", age_hours=24 * 30)
    _write_jsonl(
        pruned_dir / "events.jsonl",
        [
            {"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}},
            *_sample_events("sess-pruned")[2:],
        ],
    )
    doc_pruned = analyze_session(pruned_dir, since_cutoff_epoch=time.time() - 3600)
    assert doc_pruned["provenance"]["journal_cutoff_pruned"] is True
    assert doc_pruned["provenance"]["journal_chain_complete"] is None
    assert doc_pruned["provenance"]["missing_journal_predecessor"] is None

    # 2. Malformed previousFile must emit fixed content-free diagnostic (no raw secret leak)
    #    AND still skip its contiguous checkpoint: true records during replay!
    bad_dir = ss / "sess-badlink"
    bad_dir.mkdir(parents=True)
    _write_jsonl(
        bad_dir / "events.jsonl",
        [
            {
                "type": "session.journal_link",
                "data": {"previousFile": "/private/secret/path/leak.jsonl"},
            },
            {
                "type": "user.message",
                "checkpoint": True,
                "timestamp": "2026-12-15T10:00:01Z",
                "data": {"content": "checkpoint-copy-must-be-skipped"},
            },
            *_sample_events("sess-badlink")[2:],
        ],
    )
    doc_bad = analyze_session(bad_dir)
    assert doc_bad["provenance"]["journal_chain_complete"] is False
    assert doc_bad["provenance"]["invalid_journal_predecessor"] == "invalid-journal-link"
    assert doc_bad["limits"]["complete"] is False
    assert doc_bad["limits"]["journal_capped"] is False
    assert doc_pruned["limits"]["complete"] is True
    assert doc_bad["turns"]["user_messages"] == 0
    assert "secret" not in json.dumps(doc_bad)


def test_audit_corpus_classifies_all_anomalies_read_only(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-a"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Identical settled overlap (live + tar.gz)
    s_same = _make_live_session(ss, "sess-same", _sample_events("sess-same"), age_hours=72)
    sessions.archive_session(s_same, arc, codec="targz")
    _set_tree_age(s_same, age_hours=72)
    _set_tree_age(arc / "sess-same.tar.gz", age_hours=72)
    _set_tree_age(arc / "sess-same.workspace.yaml", age_hours=72)

    # 2. Identical overlap with fresh archive (must NOT be marked settled!)
    s_fresh_arc = _make_live_session(
        ss, "sess-fresh-arc", _sample_events("sess-fresh-arc"), age_hours=72
    )
    sessions.archive_session(s_fresh_arc, arc, codec="targz")
    _set_tree_age(s_fresh_arc, age_hours=72)
    _set_tree_age(arc / "sess-fresh-arc.tar.gz", age_hours=0.1)

    # 3. Divergent overlap (live has extra turn)
    s_div = _make_live_session(ss, "sess-div", _sample_events("sess-div"), age_hours=72)
    sessions.archive_session(s_div, arc, codec="targz")
    with (s_div / "events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({
                "type": "user.message",
                "timestamp": "2026-12-16T00:00:00Z",
                "data": {"content": "more"},
            })
            + "\n"
        )
    _set_tree_age(s_div, age_hours=72)

    # 4. Missing archive sidecars (valid single canonical archive, settled)
    stage = tmp_path / "_stage"
    s_sc = _make_live_session(
        stage, "sess-missing-sc", _sample_events("sess-missing-sc"), origin={"machine": "host-a"}
    )
    sessions.archive_session(s_sc, arc, codec="targz")
    _set_tree_age(arc / "sess-missing-sc.tar.gz", age_hours=72)
    (arc / "sess-missing-sc.workspace.yaml").unlink()
    (arc / "sess-missing-sc.origin.json").unlink()

    # 5. Divergent same-ID archive pair (.tar.gz != .zip) -> blocks sidecar repair & retirement
    s_pair1 = _make_live_session(
        ss, "sess-disagree", _sample_events("sess-disagree"), age_hours=72
    )
    sessions.archive_session(s_pair1, arc, codec="targz")
    s_pair2 = _make_live_session(
        stage,
        "sess-disagree",
        _sample_events("sess-disagree", legacy_assistant_usage=True),
        age_hours=72,
    )
    sessions.get_codec("zip").archive_dir(s_pair2, arc / "sess-disagree.zip")
    (arc / "sess-disagree.workspace.yaml").unlink()
    _set_tree_age(s_pair1, age_hours=72)

    # 6. Stale adjacent sidecar disagrees with archive -> divergent overlap
    s_stale_sc = _make_live_session(
        ss, "sess-stale-sc", _sample_events("sess-stale-sc"), age_hours=72
    )
    sessions.archive_session(s_stale_sc, arc, codec="targz")
    (arc / "sess-stale-sc.workspace.yaml").write_text("id: stale-override\n", encoding="utf-8")
    _set_tree_age(s_stale_sc, age_hours=72)

    # 7. Orphan sidecars (selector + evidence)
    for fname, body in (
        ("sess-gone.workspace.yaml", "id: sess-gone\n"),
        ("sess-gone.usage-evidence.json", '{"records": []}'),
        ("sess-gone.review-annotations.json", "[]"),
    ):
        p = arc / fname
        p.write_text(body, encoding="utf-8")
        _set_tree_age(p, age_hours=72)

    # 8. Wrapped legacy .zip and .tar.gz archives (settled)
    ev_zip = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-zip")).encode() + b"\n"
    _make_wrapped_zip(
        arc / "sess-wrap-zip.zip",
        "sess-wrap-zip",
        {"events.jsonl": ev_zip, "workspace.yaml": b"id: sess-wrap-zip\n"},
    )
    ev_tar = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-tar")).encode() + b"\n"
    _make_wrapped_targz(
        arc / "sess-wrap-tar.tar.gz",
        "sess-wrap-tar",
        {"events.jsonl": ev_tar, "workspace.yaml": b"id: sess-wrap-tar\n"},
    )

    # 9. Housekeeping dir, evidence-only dir, stub dir, replacement dir, legacy codespace
    hk = ss / ".agent-worktrees-locks"
    hk.mkdir(parents=True)
    (hk / "abc.lock").write_text("", encoding="utf-8")
    ev_only = ss / "sess-ev-only"
    ev_only.mkdir(parents=True)
    (ev_only / "usage-evidence.json").write_text('{"records": []}', encoding="utf-8")
    (ss / ".stg-remnant").mkdir(parents=True)
    (host / ".session-sync-replacement").mkdir(parents=True)
    (corpus / ".codespaces" / "old-cs" / "session-state").mkdir(parents=True)

    audit = audit_corpus(corpus, writers_quiesced=True)
    assert audit["schema"] == CORPUS_AUDIT_SCHEMA
    assert audit["errors"] == []
    counts = audit["finding_counts"]
    assert counts["live_archive_overlap_identical"] == 2
    assert counts["live_archive_overlap_divergent"] == 3  # div + disagree + stale-sc
    # Missing sidecars reported for canonical (actionable) AND wrapped/conflicting (read-only)
    assert counts["missing_archive_sidecar"] == 4
    assert audit["actionable_counts"]["extract_missing_sidecars"] == 1
    assert counts["orphan_archive_sidecar"] == 1
    assert counts["orphan_evidence_sidecar"] == 2
    assert counts["wrapped_archive"] == 2
    assert counts["housekeeping_dir_in_session_state"] == 1
    assert counts["evidence_only_session"] == 1
    assert counts["empty_or_stub_dir"] == 1
    assert counts["leftover_replacement_dir"] == 1
    assert counts["legacy_codespace_namespace"] == 1

    by_sid = {
        (f["kind"], f["session_id"]): f for f in audit["findings"] if f.get("session_id")
    }
    assert by_sid[("missing_archive_sidecar", "sess-missing-sc")]["action"] == (
        "extract_missing_sidecars"
    )
    assert by_sid[("missing_archive_sidecar", "sess-disagree")]["action"] is None
    assert by_sid[("missing_archive_sidecar", "sess-disagree")]["details"]["blocked_by_conflict"]
    assert by_sid[("missing_archive_sidecar", "sess-wrap-zip")]["action"] is None
    assert (
        by_sid[("missing_archive_sidecar", "sess-wrap-zip")]["settle_reason"]
        == "archive_requires_repack_first"
    )
    assert by_sid[("live_archive_overlap_identical", "sess-same")]["settled"] is True
    assert by_sid[("live_archive_overlap_identical", "sess-fresh-arc")]["settled"] is False
    assert (
        by_sid[("live_archive_overlap_identical", "sess-fresh-arc")]["settle_reason"]
        == "recently_modified_archive"
    )

    # Pending sync replacement transaction keeps identical live overlaps unsettled!
    ((host / ".session-sync-replacement") / "tx-pending.active").mkdir(parents=True)
    audit_pending = audit_corpus(corpus, source_filter="host-a", writers_quiesced=True)
    by_sid_p = {
        (f["kind"], f["session_id"]): f for f in audit_pending["findings"] if f.get("session_id")
    }
    assert by_sid_p[("live_archive_overlap_identical", "sess-same")]["settled"] is False
    assert (
        by_sid_p[("live_archive_overlap_identical", "sess-same")]["settle_reason"]
        == "pending_replacement_recovery"
    )
    # Audit never mutates anything on disk
    assert s_same.exists()
    assert not (arc / "sess-missing-sc.workspace.yaml").exists()


def test_cli_corpus_audit_bad_args_and_corrupt_archive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    corpus = tmp_path / "corpus"
    stage = tmp_path / "_stage"
    arc = corpus / "host-cli" / "archived"
    s_ok = _make_live_session(stage, "sess-cli-ok", _sample_events("sess-cli-ok"))
    sessions.archive_session(s_ok, arc, codec="targz")
    _set_tree_age(arc / "sess-cli-ok.tar.gz", age_hours=72)
    (arc / "sess-cli-ok.workspace.yaml").unlink()

    assert cli_main(["corpus", "audit", "--root", str(corpus), "--min-settle-hours", "nan"]) == 2
    capsys.readouterr()

    rc = cli_main(["corpus", "audit", "--root", str(corpus)])
    assert rc == 0
    audit_out = json.loads(capsys.readouterr().out)
    assert audit_out["finding_counts"]["missing_archive_sidecar"] == 1

    # Corrupt archive propagates to errors and exits 1 while still auditing healthy sessions
    (arc / "sess-corrupt.zip").write_bytes(b"not-a-zip")
    rc_corrupt = cli_main(["corpus", "audit", "--root", str(corpus)])
    assert rc_corrupt == 1
    corrupt_out = json.loads(capsys.readouterr().out)
    assert corrupt_out["finding_counts"]["archive_read_error"] == 1
    assert corrupt_out["errors"]

    # Unknown --source fails explicitly with source_error and exit code 1
    rc_missing = cli_main(["corpus", "audit", "--root", str(corpus), "--source", "no-such-host"])
    assert rc_missing == 1
    missing_out = json.loads(capsys.readouterr().out)
    assert missing_out["source_count"] == 0
    assert missing_out["finding_counts"]["source_error"] == 1
    assert missing_out["errors"]


def test_rotated_wrapped_archives_mixed_daily_discovery_and_source_filter(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    arc = corpus / "host-good" / "archived"
    arc.mkdir(parents=True)

    evs = _sample_events("sess-wrap-rot")
    seg1 = "\n".join(json.dumps(e) for e in evs[:2]).encode() + b"\n"
    head = (
        "\n".join(
            json.dumps(e)
            for e in [
                {"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}},
                *evs[2:],
            ]
        ).encode()
        + b"\n"
    )
    _make_wrapped_zip(
        arc / "sess-wrap-rot.zip",
        "sess-wrap-rot",
        {"events.1.jsonl": seg1, "events.jsonl": head, "workspace.yaml": b"id: sess-wrap-rot\n"},
    )
    doc = analyze_session(arc / "sess-wrap-rot.zip")
    assert doc["usage"]["totals"]["calls"] == 1
    assert doc["provenance"]["journal_segments"] == 2
    assert doc["provenance"]["journal_chain_complete"] is True

    _make_wrapped_targz(
        arc / "sess-wrap-brk.tar.gz",
        "sess-wrap-brk",
        {"events.jsonl": head, "workspace.yaml": b"id: sess-wrap-brk\n"},
    )
    stage = tmp_path / "_stage"
    s_mix = _make_live_session(stage, "sess-mix", _sample_events("sess-mix"))
    sessions.archive_session(s_mix, arc, codec="targz")
    mix_files = {p.name: p.read_bytes() for p in s_mix.iterdir() if p.is_file()}
    _make_wrapped_zip(arc / "sess-mix.zip", "sess-mix", mix_files)

    # Unrelated broken sibling host with invalid .archive-source.json
    bad_host = corpus / "host-bad"
    bad_host.mkdir()
    (bad_host / ".archive-source.json").write_text("{not-json", encoding="utf-8")

    scoped = audit_corpus(corpus, source_filter="host-good", writers_quiesced=True)
    assert scoped["errors"] == []
    assert scoped["finding_counts"]["broken_journal_chain"] == 1
    assert scoped["finding_counts"]["same_store_format_overlap_identical"] == 1

    out_dir = tmp_path / "analytics"
    daily = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-good")
    assert daily["errors"] == []
    assert daily["sessions_included"] == 3


def test_nested_metadata_precedence_and_duplicate_tar_rejection(tmp_path: Path) -> None:
    stage = tmp_path / "_stage_nest"
    s_nest = _make_live_session(
        stage,
        "sess-nest",
        _sample_events("sess-nest"),
        extra_files={"files/workspace.yaml": "repository: evil/nested-attachment\n"},
    )
    (s_nest / "workspace.yaml").write_text(
        "id: sess-nest\nrepository: real/embedded\n", encoding="utf-8"
    )
    arc_nest = tmp_path / "arc_nest"
    sessions.archive_session(s_nest, arc_nest, codec="targz")
    # Present empty sidecar must win over embedded workspace.yaml
    (arc_nest / "sess-nest.workspace.yaml").write_text("", encoding="utf-8")
    doc_empty_sc = analyze_session(arc_nest / "sess-nest.tar.gz")
    assert doc_empty_sc["repository"] is None

    # Canonical archive lacking root workspace.yaml must ignore nested attachments
    tar_only_nested = arc_nest / "sess-only-nested.tar.gz"
    ev_bytes = (
        "\n".join(json.dumps(e) for e in _sample_events("sess-only-nested")).encode() + b"\n"
    )
    with tarfile.open(tar_only_nested, "w:gz") as tf:
        for mname, data in (
            ("events.jsonl", ev_bytes),
            ("files/workspace.yaml", b"repository: evil/nested-attachment\n"),
            ("sess-only-nested/workspace.yaml", b"repository: evil/id-subdir\n"),
        ):
            info = tarfile.TarInfo(name=mname)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    doc_nested = analyze_session(tar_only_nested)
    assert doc_nested["repository"] is None

    # Rotated TAR with duplicate events.1.jsonl entry MUST be rejected by strict staging
    dup_tar = arc_nest / "sess-dup-rot.tar.gz"
    head_rot = (
        json.dumps({"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}})
        + "\n"
        + ev_bytes.decode()
    ).encode()
    with tarfile.open(dup_tar, "w:gz") as tf:
        for mname, data in (
            ("events.jsonl", head_rot),
            ("events.1.jsonl", b'{"type":"user.message","data":{"content":"a"}}\n'),
            ("events.1.jsonl", b'{"type":"user.message","data":{"content":"b"}}\n'),
        ):
            info = tarfile.TarInfo(name=mname)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    with pytest.raises(ValueError, match="duplicate"):
        analyze_session(dup_tar)


def test_single_scan_tar_dir_header_single_open_zip_and_pair_cache_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Wrapped TAR with explicit <id> directory header + both sidecars -> 1 full pass!
    arc_dir = tmp_path / "arc_wrap_ue"
    ev_bare = (
        json.dumps({"type": "session.start", "timestamp": "2026-12-12T10:00:00Z", "data": {}})
        + "\n"
    ).encode()
    ue_bytes = json.dumps({
        "records": [
            {
                "source": "session-store",
                "values": {
                    "model": "model-alpha",
                    "input_tokens": 1200,
                    "output_tokens": 300,
                    "created_at": "2026-12-12T10:00:05Z",
                },
            }
        ]
    }).encode()
    tar_p = arc_dir / "sess-wrap-dir.tar.gz"
    _make_wrapped_targz(
        tar_p,
        "sess-wrap-dir",
        {"events.jsonl": ev_bare, "usage-evidence.json": ue_bytes},
        include_dir_header=True,
    )
    (arc_dir / "sess-wrap-dir.workspace.yaml").write_text("id: sess-wrap-dir\n", encoding="utf-8")
    (arc_dir / "sess-wrap-dir.origin.json").write_text('{"machine": "host-u"}', encoding="utf-8")

    targz_codec = sessions.get_codec("targz")
    full_tar_passes = 0
    orig_stage = targz_codec.stage_members_bounded
    orig_open = targz_codec.open_member

    def _counting_stage(*args: Any, **kwargs: Any) -> Any:
        nonlocal full_tar_passes
        full_tar_passes += 1
        return orig_stage(*args, **kwargs)

    @contextmanager
    def _counting_open(*args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal full_tar_passes
        full_tar_passes += 1
        with orig_open(*args, **kwargs) as fh:
            yield fh

    monkeypatch.setattr(targz_codec, "stage_members_bounded", _counting_stage)
    monkeypatch.setattr(targz_codec, "open_member", _counting_open)
    doc = analyze_session(tar_p)
    assert full_tar_passes == 1
    assert doc["accounting_source"] == "usage-evidence"
    assert doc["usage"]["totals"]["total_tokens"] == 1500

    # 2. Canonical ZIP with both sidecars -> EXACTLY 1 central-directory scan!
    stage_z = tmp_path / "_stage_z"
    s_cz = _make_live_session(
        stage_z, "sess-canon-zip", _sample_events("sess-canon-zip"), origin={"machine": "host-z"}
    )
    arc_z = tmp_path / "arc_z"
    sessions.archive_session(s_cz, arc_z, codec="zip")
    zip_cd_scans = 0
    orig_zip_members = session_codecs._zip_members

    def _counting_zip_members(*args: Any, **kwargs: Any) -> Any:
        nonlocal zip_cd_scans
        zip_cd_scans += 1
        return orig_zip_members(*args, **kwargs)

    monkeypatch.setattr(analytics_io, "_zip_members", _counting_zip_members)
    monkeypatch.setattr(session_codecs, "_zip_members", _counting_zip_members)
    doc_cz = analyze_session(arc_z / "sess-canon-zip.zip")
    assert zip_cd_scans == 1
    assert doc_cz["usage"]["totals"]["total_tokens"] == 4500

    # 3. Pair cache behavior: reliable POSIX ctime caches hits & invalidates on atomic
    #    same-size/same-mtime replacement; unreliable Windows ctime disables reuse.
    monkeypatch.setattr(analytics_daily, "_PAIR_CACHE_RELIABLE_CTIME", True)
    corpus = tmp_path / "corpus_pair"
    c_arc = corpus / "host-p" / "archived"
    stage = tmp_path / "_stage_p"
    s_p = _make_live_session(stage, "sess-pair-cache", _sample_events("sess-pair-cache"))
    sessions.archive_session(s_p, c_arc, codec="targz")
    _make_wrapped_zip(
        c_arc / "sess-pair-cache.zip",
        "sess-pair-cache",
        {p.name: p.read_bytes() for p in s_p.iterdir() if p.is_file()},
    )
    out_dir = tmp_path / "analytics_pair"
    first = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-p")
    assert first["errors"] == []
    assert first["sessions_included"] == 1

    digest_calls = 0
    zip_codec = sessions.get_codec("zip")
    orig_zip_digests = zip_codec.member_digests
    orig_tar_digests = targz_codec.member_digests

    def _count_zip(*args: Any, **kwargs: Any) -> Any:
        nonlocal digest_calls
        digest_calls += 1
        return orig_zip_digests(*args, **kwargs)

    def _count_tar(*args: Any, **kwargs: Any) -> Any:
        nonlocal digest_calls
        digest_calls += 1
        return orig_tar_digests(*args, **kwargs)

    monkeypatch.setattr(zip_codec, "member_digests", _count_zip)
    monkeypatch.setattr(targz_codec, "member_digests", _count_tar)
    second = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-p")
    assert second["errors"] == []
    assert second["cache_hits"] == 1
    assert digest_calls == 0

    # When ctime is unreliable (Windows), pair-cache reuse is disabled (always re-verifies!)
    monkeypatch.setattr(analytics_daily, "_PAIR_CACHE_RELIABLE_CTIME", False)
    second_win = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-p")
    assert second_win["errors"] == []
    assert digest_calls == 2

    # Atomically replace BOTH archives with a new matching pair preserving the selected
    # archive's size & mtime -> analytics fingerprint MUST miss cache and recompute usage!
    monkeypatch.setattr(analytics_daily, "_PAIR_CACHE_RELIABLE_CTIME", True)
    sel_tar = c_arc / "sess-pair-cache.tar.gz"
    sel_stat = sel_tar.stat()
    v2_events = _sample_events("sess-pair-cache")
    v2_events[3]["data"]["usage"]["outputTokens"] = 999
    v2_events[3]["data"]["usage"]["copilotUsage"]["tokenDetails"][2]["tokenCount"] = 999
    stage_v2 = tmp_path / "_stage_v2"
    s_v2 = _make_live_session(stage_v2, "sess-pair-cache", v2_events)
    tmp_arc_dir = tmp_path / "_tmp_arc_v2"
    sessions.archive_session(s_v2, tmp_arc_dir, codec="targz")
    new_tar = tmp_arc_dir / "sess-pair-cache.tar.gz"
    # Match exact size if smaller via trailing gzip/tar padding or verify inode changes
    os.utime(new_tar, ns=(sel_stat.st_atime_ns, sel_stat.st_mtime_ns))
    os.replace(new_tar, sel_tar)
    os.utime(sel_tar, ns=(sel_stat.st_atime_ns, sel_stat.st_mtime_ns))
    _make_wrapped_zip(
        c_arc / "sess-pair-cache.zip",
        "sess-pair-cache",
        {p.name: p.read_bytes() for p in s_v2.iterdir() if p.is_file()},
    )
    recomputed = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-p")
    assert recomputed["errors"] == []
    assert recomputed["cache_hits"] == 0
    idx_v2 = json.loads((out_dir / "rollups" / "sessions-index.json").read_text(encoding="utf-8"))
    assert idx_v2["sessions"][0]["usage"]["totals"]["total_tokens"] == 4999

    # Atomically replace the non-selected .zip with a divergent .zip having identical
    # size and mtime (new inode via os.replace -> pair stamp MUST change!)
    digest_calls = 0
    orig_zip_path = c_arc / "sess-pair-cache.zip"
    orig_stat = orig_zip_path.stat()
    div_files = {p.name: p.read_bytes() for p in s_v2.iterdir() if p.is_file()}
    div_files["events.jsonl"] = div_files["events.jsonl"].replace(b'"hi"', b'"zz"')
    repl_zip = c_arc / ".replacement.tmp"
    with zipfile.ZipFile(repl_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        for rel, data in div_files.items():
            zf.writestr(f"sess-pair-cache/{rel}", data)
    if repl_zip.stat().st_size != orig_stat.st_size:
        with zipfile.ZipFile(repl_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel, data in div_files.items():
                zf.writestr(f"sess-pair-cache/{rel}", data)
            diff = orig_stat.st_size - repl_zip.stat().st_size
            if diff > 0:
                zf.comment = b"x" * diff
    os.utime(repl_zip, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
    os.replace(repl_zip, orig_zip_path)
    os.utime(orig_zip_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    third = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-p")
    assert digest_calls >= 2
    assert any("divergent session archive representations" in err for err in third["errors"])

    # 4. Oversized metadata sidecar (> 1 MiB) fails cleanly instead of unbounded read
    (arc_dir / "sess-wrap-dir.workspace.yaml").write_bytes(b"a" * (1024 * 1024 + 16))
    with pytest.raises(ValueError, match="byte budget"):
        analyze_session(tar_p)


def test_daily_analytics_rejects_nonregular_and_dangling_archive_entries(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    arc = corpus / "host-bad-entry" / "archived"
    arc.mkdir(parents=True)
    # Non-regular directory disguised as an archive filename -> MUST fail, never silently drop!
    (arc / "sess-dir-as-zip.zip").mkdir()

    out_dir = tmp_path / "analytics"
    summary = compile_daily_analytics(
        out_dir=out_dir, corpus_root=corpus, machine="host-bad-entry"
    )
    assert any("not regular" in err for err in summary["errors"])

    # corpus_audit MUST also reject non-regular archive candidates explicitly
    audit_bad = audit_corpus(corpus, source_filter="host-bad-entry")
    assert any("not regular" in err for err in audit_bad["errors"])
    assert audit_bad["finding_counts"]["source_error"] == 1

    # Dangling symlink in archived/ (when platform permits symlinks) -> MUST also fail closed
    corpus2 = tmp_path / "corpus2"
    arc2 = corpus2 / "host-dangling" / "archived"
    arc2.mkdir(parents=True)
    try:
        (arc2 / "sess-dangling.zip").symlink_to(tmp_path / "does-not-exist.zip")
    except OSError:
        return
    summary2 = compile_daily_analytics(
        out_dir=tmp_path / "analytics2", corpus_root=corpus2, machine="host-dangling"
    )
    assert any("not regular" in err for err in summary2["errors"])


def test_journal_prefix_probe_bounds_line_reads_and_reports_unknown(tmp_path: Path) -> None:
    class _BoundedOnlyStream:
        def __init__(self, text: str) -> None:
            self._inner = io.StringIO(text)
            self.readline_args: list[int] = []

        def readline(self, size: int = -1) -> str:
            self.readline_args.append(size)
            assert size > 0, "unbounded readline() called during prefix inspection"
            return self._inner.readline(size)

        def __iter__(self) -> Iterator[str]:
            raise AssertionError("unbounded line iteration called during prefix inspection")

    # 1. Oversized first line -> bounded readline, unknown status, prefix_oversized True
    huge_first = _BoundedOnlyStream("{" + ("a" * 500) + "}\n")

    @contextmanager
    def _open_first(name: str) -> Iterator[Any]:
        yield huge_first if name == "events.jsonl" else None

    st_first = inspect_journal_chain(_open_first, max_line_chars=64)
    assert st_first.prefix_oversized is True
    assert st_first.complete is None
    assert huge_first.readline_args == [65]

    # 2. Valid journal_link followed by oversized checkpoint/body line -> bounded & unknown
    link_line = json.dumps(
        {"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}}
    )
    huge_second = _BoundedOnlyStream(link_line + "\n" + ("{" + "b" * 500 + "}\n"))
    prev_seg = _BoundedOnlyStream('{"type":"session.start","data":{}}\n')

    @contextmanager
    def _open_second(name: str) -> Iterator[Any]:
        if name == "events.jsonl":
            yield huge_second
        elif name == "events.1.jsonl":
            yield prev_seg
        else:
            yield None

    st_second = inspect_journal_chain(_open_second, max_line_chars=128)
    assert st_second.declared_rotation is True
    assert st_second.prefix_oversized is True
    assert st_second.complete is None
    assert st_second.segments == ("events.1.jsonl", "events.jsonl")
    assert all(arg == 129 for arg in huge_second.readline_args)
    assert all(arg == 129 for arg in prev_seg.readline_args)

    # 3. Bounded TAR peek rejects oversized PAX extended header under MAX_TAR_METADATA_BYTES
    tar_path = tmp_path / "oversized-pax.tar.gz"
    with tarfile.open(tar_path, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        info = tarfile.TarInfo(name="sess-pax/events.jsonl")
        info.pax_headers = {"comment": "x" * 2048}
        data = b"{}\n"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    orig_meta_limit = session_codecs.MAX_TAR_METADATA_BYTES
    try:
        session_codecs.MAX_TAR_METADATA_BYTES = 512
        with pytest.raises(ValueError, match="metadata byte budget"):
            analytics_io.peek_tar_first_member_name(tar_path)
    finally:
        session_codecs.MAX_TAR_METADATA_BYTES = orig_meta_limit


def test_bounded_tar_limits_with_sidecars_single_pass_audit_and_oversized_checkpoint_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Canonical TAR with BOTH sidecars enforces the same TAR limits (duplicates, symlinks)
    arc_dir = tmp_path / "arc_limits"
    arc_dir.mkdir()
    ev_bytes = "\n".join(json.dumps(e) for e in _sample_events("sess-tar-lim")).encode() + b"\n"
    bad_tar = arc_dir / "sess-tar-lim.tar.gz"
    with tarfile.open(bad_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name="events.jsonl")
        info.size = len(ev_bytes)
        tf.addfile(info, io.BytesIO(ev_bytes))
        dup = tarfile.TarInfo(name="events.jsonl")
        dup.size = len(ev_bytes)
        tf.addfile(dup, io.BytesIO(ev_bytes))
    # Rejected WITHOUT sidecars
    with pytest.raises(ValueError, match="duplicate"):
        analyze_session(bad_tar)
    # Rejected IDENTICALLY WITH both sidecars present!
    (arc_dir / "sess-tar-lim.workspace.yaml").write_text("id: sess-tar-lim\n", encoding="utf-8")
    (arc_dir / "sess-tar-lim.origin.json").write_text('{"machine": "host-lim"}', encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        analyze_session(bad_tar)

    # 2. Oversized checkpoint + normal checkpoint + real event in BOTH head and predecessor:
    #    replay MUST filter every checkpoint and yield only real original events!
    evs = _sample_events("sess-big-cp")
    seg1_text = json.dumps(evs[0]) + "\n"
    big_cp_prev = json.dumps(
        {"type": "tool.execution_complete", "checkpoint": True, "data": {"blob": "x" * 300}}
    )
    norm_cp_prev = json.dumps({"type": "session.model_change", "checkpoint": True, "data": {}})
    seg2_text = (
        json.dumps({"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}})
        + "\n"
        + big_cp_prev
        + "\n"
        + norm_cp_prev
        + "\n"
        + json.dumps(evs[1])
        + "\n"
    )
    big_cp_head = json.dumps(
        {"type": "tool.execution_complete", "checkpoint": True, "data": {"blob": "y" * 300}}
    )
    norm_cp_head = json.dumps({"type": "session.model_change", "checkpoint": True, "data": {}})
    head_text = (
        json.dumps({"type": "session.journal_link", "data": {"previousFile": "events.2.jsonl"}})
        + "\n"
        + big_cp_head
        + "\n"
        + norm_cp_head
        + "\n"
        + json.dumps(evs[2])
        + "\n"
    )
    seg_map = {
        "events.jsonl": head_text,
        "events.2.jsonl": seg2_text,
        "events.1.jsonl": seg1_text,
    }

    @contextmanager
    def _open_mem(name: str) -> Iterator[Any]:
        body = seg_map.get(name)
        yield io.StringIO(body) if body is not None else None

    sink: list[Any] = []
    replayed = [
        json.loads(line)
        for line in iter_history_lines_with_status(
            _open_mem, sink, max_line_chars=128, max_replay_line_chars=1024
        )
        if line.strip()
    ]
    assert [e["type"] for e in replayed] == [
        "session.start",
        "user.message",
        "assistant.turn_start",
    ]
    assert all(e.get("checkpoint") is not True for e in replayed)
    assert sink and sink[0].prefix_oversized is True
    assert sink[0].prefix_unclassified is False
    assert sink[0].complete is True

    # When a checkpoint exceeds even max_replay_line_chars, replay never calls unbounded
    # readline() and reports unknown completeness (prefix_unclassified=True, complete=None).
    class _BoundedReplayStream:
        def __init__(self, text: str) -> None:
            self._inner = io.StringIO(text)

        def readline(self, size: int = -1) -> str:
            assert size > 0, "unbounded readline() called during replay prefix scan"
            return self._inner.readline(size)

        def __iter__(self) -> Iterator[str]:
            return iter(self._inner)

    @contextmanager
    def _open_mem_bounded(name: str) -> Iterator[Any]:
        body = seg_map.get(name)
        yield _BoundedReplayStream(body) if body is not None else None

    sink_cap: list[Any] = []
    cap_lines = list(
        iter_history_lines_with_status(
            _open_mem_bounded, sink_cap, max_line_chars=64, max_replay_line_chars=220
        )
    )
    assert sink_cap and sink_cap[0].prefix_oversized is True
    assert sink_cap[0].prefix_unclassified is True
    assert sink_cap[0].complete is None
    # Oversized checkpoints are drained in chunks, normal checkpoints are still skipped,
    # and all valid body events across seg1, seg2, and head still replay cleanly!
    assert [json.loads(ln)["type"] for ln in cap_lines if ln.strip()] == [
        "session.start",
        "user.message",
        "assistant.turn_start",
    ]

    # 3. Single-pass, zero-temp-disk corpus_audit: 1 ZIP CD scan, 1 bounded TAR open, 0 mkdtemp!
    corpus_sp = tmp_path / "corpus_sp"
    sp_arc = corpus_sp / "host-sp" / "archived"
    sp_arc.mkdir(parents=True)
    _make_wrapped_zip(
        sp_arc / "sess-sp-zip.zip",
        "sess-sp-zip",
        {"events.jsonl": head_text.encode(), "events.1.jsonl": seg1_text.encode(),
         "events.2.jsonl": seg2_text.encode()},
    )
    _make_wrapped_targz(
        sp_arc / "sess-sp-tar.tar.gz",
        "sess-sp-tar",
        {"events.jsonl": head_text.encode(), "events.1.jsonl": seg1_text.encode(),
         "events.2.jsonl": seg2_text.encode()},
    )

    zip_scans = 0
    tar_opens = 0
    mkdtemp_calls = 0
    orig_zm = session_codecs._zip_members
    orig_open_tar = session_codecs._open_bounded_tar
    orig_mkdtemp = tempfile.mkdtemp

    def _cnt_zm(*args: Any, **kwargs: Any) -> Any:
        nonlocal zip_scans
        zip_scans += 1
        return orig_zm(*args, **kwargs)

    @contextmanager
    def _cnt_tar(*args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal tar_opens
        tar_opens += 1
        with orig_open_tar(*args, **kwargs) as tf:
            yield tf

    def _cnt_mkdtemp(*args: Any, **kwargs: Any) -> Any:
        nonlocal mkdtemp_calls
        mkdtemp_calls += 1
        return orig_mkdtemp(*args, **kwargs)

    monkeypatch.setattr(analytics_io, "_zip_members", _cnt_zm)
    monkeypatch.setattr(analytics_archive_io, "_zip_members", _cnt_zm)
    monkeypatch.setattr(session_codecs, "_zip_members", _cnt_zm)
    monkeypatch.setattr(analytics_archive_io, "_open_bounded_tar", _cnt_tar)
    monkeypatch.setattr(tempfile, "mkdtemp", _cnt_mkdtemp)

    sp_res = audit_corpus(corpus_sp, source_filter="host-sp")
    assert sp_res["errors"] == []
    assert zip_scans == 1
    assert tar_opens == 1
    assert mkdtemp_calls == 0

    # 4. Short rotated canonical TAR with both sidecars abandons probe without draining rest
    rot_can = arc_dir / "sess-rot-can.tar.gz"
    short_head = (
        json.dumps({"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}})
        + "\n"
        + json.dumps(evs[2])
        + "\n"
    ).encode()
    prev_ev = (json.dumps(evs[0]) + "\n" + json.dumps(evs[1]) + "\n").encode()
    with tarfile.open(rot_can, "w:gz") as tf:
        for mname, data in (("events.jsonl", short_head), ("events.1.jsonl", prev_ev)):
            mi = tarfile.TarInfo(name=mname)
            mi.size = len(data)
            tf.addfile(mi, io.BytesIO(data))
    (arc_dir / "sess-rot-can.workspace.yaml").write_text("id: sess-rot-can\n", encoding="utf-8")
    (arc_dir / "sess-rot-can.origin.json").write_text('{"machine": "host-r"}', encoding="utf-8")

    drained_after_head = 0
    orig_copy = session_codecs._copy_and_digest

    def _track_drain(*args: Any, **kwargs: Any) -> Any:
        nonlocal drained_after_head
        drained_after_head += 1
        return orig_copy(*args, **kwargs)

    monkeypatch.setattr(analytics_archive_io, "_copy_and_digest", _track_drain)
    doc_rc = analyze_session(rot_can)
    assert doc_rc["provenance"]["journal_segments"] == 2
    assert doc_rc["provenance"]["journal_chain_complete"] is True
    assert drained_after_head == 0

    # 5. Canonical TAR with both sidecars & no transcript usage captures trailing
    #    usage-evidence.json (or its absence) in ONE pass; non-object JSON degrades cleanly!
    ue_tar = arc_dir / "sess-can-ue.tar.gz"
    bare_ev = (
        json.dumps({"type": "session.start", "timestamp": "2026-12-15T10:00:00Z", "data": {}})
        + "\n"
    ).encode()
    ue_body = json.dumps({
        "records": [
            {
                "source": "session-store",
                "values": {
                    "model": "model-alpha",
                    "input_tokens": 700,
                    "output_tokens": 100,
                    "created_at": "2026-12-15T10:00:02Z",
                },
            }
        ]
    }).encode()
    with tarfile.open(ue_tar, "w:gz") as tf:
        for mname, data in (("events.jsonl", bare_ev), ("usage-evidence.json", ue_body)):
            mi = tarfile.TarInfo(name=mname)
            mi.size = len(data)
            tf.addfile(mi, io.BytesIO(data))
    (arc_dir / "sess-can-ue.workspace.yaml").write_text("id: sess-can-ue\n", encoding="utf-8")
    (arc_dir / "sess-can-ue.origin.json").write_text('{"machine": "host-ue"}', encoding="utf-8")

    tar_opens = 0
    doc_ue = analyze_session(ue_tar)
    assert doc_ue["accounting_source"] == "usage-evidence"
    assert doc_ue["usage"]["totals"]["total_tokens"] == 800
    assert tar_opens == 2  # 1 header peek + 1 single full stream pass (NO 2nd decompression!)

    # Non-object usage-evidence.json ("null" / "[]") must never raise AttributeError
    assert analytics_io._parse_usage_evidence_bytes(b"null") == []
    assert analytics_io._parse_usage_evidence_bytes(b"[]") == []

    # 6. Nested files/inuse.*.lock is NOT ignored by --ignore-stale-locks; size-mismatch
    #    live overlap skips hashing; unsettled findings are excluded from actionable_counts.
    corpus_lk = tmp_path / "corpus_lk"
    lk_ss = corpus_lk / "host-lk" / "session-state"
    lk_arc = corpus_lk / "host-lk" / "archived"
    s_lk = _make_live_session(lk_ss, "sess-lk", _sample_events("sess-lk"), age_hours=72)
    sessions.archive_session(s_lk, lk_arc, codec="targz")
    (s_lk / "files").mkdir(exist_ok=True)
    (s_lk / "files" / "inuse.999.lock").write_text("attachment", encoding="utf-8")
    _set_tree_age(s_lk, age_hours=72)
    _set_tree_age(lk_arc / "sess-lk.tar.gz", age_hours=72)
    _set_tree_age(lk_arc / "sess-lk.workspace.yaml", age_hours=72)

    lk_res = audit_corpus(
        corpus_lk, source_filter="host-lk", ignore_stale_locks=True, writers_quiesced=True
    )
    assert lk_res["finding_counts"].get("live_archive_overlap_divergent") == 1
    assert lk_res["actionable_counts"] == {}

    # Unsettled findings (writers_quiesced=False) MUST NOT appear in actionable_counts
    (s_lk / "files" / "inuse.999.lock").unlink()
    lk_unsettled = audit_corpus(corpus_lk, source_filter="host-lk", writers_quiesced=False)
    assert lk_unsettled["finding_counts"]["live_archive_overlap_identical"] == 1
    assert lk_unsettled["actionable_counts"] == {}

    # 7. Journal cap (prefix_unclassified) sets limits.complete=False & limits.journal_capped=True
    ss_cap = tmp_path / "ss_cap"
    s_cap = _make_live_session(ss_cap, "sess-jcap", _sample_events("sess-jcap"))
    (s_cap / "events.jsonl").write_text("{" + ("z" * 400) + "}\n", encoding="utf-8")
    monkeypatch.setattr("agent_logger.journal_chain._MAX_PREFIX_LINE_CHARS", 64)
    monkeypatch.setattr("agent_logger.journal_chain._MAX_REPLAY_PREFIX_LINE_CHARS", 128)
    doc_jcap = analyze_session(s_cap)
    assert doc_jcap["limits"]["complete"] is False
    assert doc_jcap["limits"]["journal_capped"] is True


def test_wrapped_policy_state_root_deferred_ue_readonly_codec_and_audit_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from agent_logger.sync.analytics_hook import _hub_ref_admitted
    from agent_logger.sync.worktree_state_namespace import _MARKER as WORKTREE_STATE_MARKER

    # 1. Post-push policy checks read wrapped archive repository metadata (denylist & allowlist)
    pol_arc = tmp_path / "pol_arc"
    ev_pol = "\n".join(json.dumps(e) for e in _sample_events("sess-pol")).encode() + b"\n"
    _make_wrapped_zip(
        pol_arc / "sess-pol.zip",
        "sess-pol",
        {
            "events.jsonl": ev_pol,
            "workspace.yaml": b"id: sess-pol\nrepository: acme/secret-repo\n",
        },
    )
    pol_ref = sessions.SessionRef(
        id="sess-pol", kind="archive", path=pol_arc / "sess-pol.zip", store=pol_arc
    )
    deny_cfg = SimpleNamespace(
        sync_repo_allowlist=[],
        sync_repo_denylist=["secret-repo"],
        sync_repo_allowlist_fail_closed=False,
        sync_require_repo_opt_in=False,
    )
    allow_cfg = SimpleNamespace(
        sync_repo_allowlist=["secret-repo"],
        sync_repo_denylist=[],
        sync_repo_allowlist_fail_closed=True,
        sync_require_repo_opt_in=False,
    )
    assert _hub_ref_admitted(pol_ref, deny_cfg) is False
    assert _hub_ref_admitted(pol_ref, allow_cfg) is True

    # 2. --state-root shares wrapper-aware archive selection with --corpus
    sroot = tmp_path / "sroot"
    (sroot / "session-state").mkdir(parents=True)
    sr_arc = sroot / "archived"
    sr_stage = tmp_path / "_sr_stage"
    s_sr = _make_live_session(sr_stage, "sess-sr", _sample_events("sess-sr"))
    sessions.archive_session(s_sr, sr_arc, codec="targz")
    _make_wrapped_zip(
        sr_arc / "sess-sr.zip",
        "sess-sr",
        {p.name: p.read_bytes() for p in s_sr.iterdir() if p.is_file()},
    )
    sr_res = compile_daily_analytics(out_dir=tmp_path / "out_sr", state_root=sroot)
    assert sr_res["errors"] == []
    assert sr_res["sessions_included"] == 1

    # 3. UTF-8 BOM usage-evidence.json parses cleanly
    bom_ue = b'\xef\xbb\xbf{"records":[{"source":"session-store","values":{"input_tokens":5}}]}'
    assert len(analytics_io._parse_usage_evidence_bytes(bom_ue)) == 1

    # 4. Canonical TAR with >1 MiB nested <id>/workspace.yaml attachment & oversized
    #    usage-evidence.json succeeds when transcript already provides usage!
    att_arc = tmp_path / "att_arc"
    att_arc.mkdir()
    att_tar = att_arc / "sess-att.tar.gz"
    ev_full = "\n".join(json.dumps(e) for e in _sample_events("sess-att")).encode() + b"\n"
    monkeypatch.setattr(analytics_archive_io, "MAX_USAGE_EVIDENCE_BYTES", 64)
    monkeypatch.setattr(analytics_archive_io, "META_MEMBER_LIMITS", {
        "workspace.yaml": 64,
        "origin.json": 64,
        "usage-evidence.json": 64,
    })
    monkeypatch.setattr(
        analytics_io, "_META_MEMBER_LIMITS", analytics_archive_io.META_MEMBER_LIMITS
    )
    with tarfile.open(att_tar, "w:gz") as tf:
        for mname, data in (
            ("events.jsonl", ev_full),
            ("sess-att/workspace.yaml", b"x" * 200),
            ("usage-evidence.json", b"{" + b" " * 200 + b"}"),
        ):
            mi = tarfile.TarInfo(name=mname)
            mi.size = len(data)
            tf.addfile(mi, io.BytesIO(data))
    doc_att = analyze_session(att_tar)
    assert doc_att["usage"]["totals"]["total_tokens"] == 4500

    # 5. Rotated TAR in TarGzCodec's real alphabetical order (events.1.jsonl before events.jsonl)
    #    routes straight to single-pass staging without opening events.1.jsonl twice!
    rot_stage = tmp_path / "_rot_stage"
    rdir = rot_stage / "sess-rot-real"
    rdir.mkdir(parents=True)
    evs_r = _sample_events("sess-rot-real")
    _write_jsonl(rdir / "events.1.jsonl", evs_r[:2])
    _write_jsonl(
        rdir / "events.jsonl",
        [{"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}}, *evs_r[2:]],
    )
    (rdir / "workspace.yaml").write_text("id: sess-rot-real\n", encoding="utf-8")
    (rdir / "origin.json").write_text('{"machine": "host-rr"}', encoding="utf-8")
    rr_arc = tmp_path / "rr_arc"
    sessions.archive_session(rdir, rr_arc, codec="targz")
    full_stages = 0
    tz_codec = sessions.get_codec("targz")
    orig_st = tz_codec.stage_members_bounded

    def _cnt_st(*args: Any, **kwargs: Any) -> Any:
        nonlocal full_stages
        full_stages += 1
        return orig_st(*args, **kwargs)

    monkeypatch.setattr(tz_codec, "stage_members_bounded", _cnt_st)
    doc_rr = analyze_session(rr_arc / "sess-rot-real.tar.gz")
    assert full_stages == 1
    assert doc_rr["provenance"]["journal_segments"] == 2
    assert doc_rr["usage"]["totals"]["total_tokens"] == 4500

    # 6. Custom ReadOnlyCodec (no stage_members_bounded / read_member_bounded) stays readable!
    class _MemReadOnlyCodec(sessions.Codec):
        name = "memro"
        suffix = ".memro"

        def read_member(self, archive: Path, member: str) -> bytes | None:
            return ev_full if member == "events.jsonl" else None

        def extract_all(self, archive: Path, dest_dir: Path) -> None:
            pass

        def list_members(self, archive: Path) -> list[str]:
            return ["events.jsonl"]

    sessions.CODECS["memro"] = _MemReadOnlyCodec()
    try:
        ro_file = tmp_path / "sess-ro.memro"
        ro_file.write_bytes(b"stub")
        doc_ro = analyze_session(ro_file)
        assert doc_ro["usage"]["totals"]["total_tokens"] == 4500
    finally:
        sessions.CODECS.pop("memro", None)

    # 7. Audit: worktree-state live overlap refused, empty ".zip" rejected, unreadable sibling
    #    reports same_store_format_overlap_unverified, and ZIP audit opens each member ONCE!
    ec_corpus = tmp_path / "ec_corpus"
    ec_ss = ec_corpus / "host-ec" / "session-state"
    ec_arc = ec_corpus / "host-ec" / "archived"
    s_wt = _make_live_session(ec_ss, "sess-wt", _sample_events("sess-wt"), age_hours=72)
    sessions.archive_session(s_wt, ec_arc, codec="zip")
    # Inject worktree-state marker into live copy AND re-archive so bytes match identically
    wt_dir = s_wt / "worktree-state"
    wt_dir.mkdir()
    (wt_dir / WORKTREE_STATE_MARKER).write_text('{"schema_version": 1}\n', encoding="utf-8")
    _set_tree_age(s_wt, age_hours=72)
    sessions.get_codec("zip").archive_dir(s_wt, ec_arc / "sess-wt.zip")
    _set_tree_age(ec_arc / "sess-wt.zip", age_hours=72)
    _set_tree_age(ec_arc / "sess-wt.workspace.yaml", age_hours=72)

    # Empty session ID ".zip"
    (ec_arc / ".zip").write_bytes((ec_arc / "sess-wt.zip").read_bytes())

    # Readable TAR + corrupt ZIP for same ID -> unverified overlap
    s_uv = _make_live_session(sr_stage, "sess-uv", _sample_events("sess-uv"), age_hours=72)
    sessions.archive_session(s_uv, ec_arc, codec="targz")
    (ec_arc / "sess-uv.zip").write_bytes(b"corrupt")

    # Count ZipFile.open calls during audit of sess-wt.zip (1 open per member, zero reopens!)
    member_opens = 0
    orig_zf_open = zipfile.ZipFile.open

    def _cnt_zf_open(self: zipfile.ZipFile, *args: Any, **kwargs: Any) -> Any:
        nonlocal member_opens
        member_opens += 1
        return orig_zf_open(self, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", _cnt_zf_open)
    ec_res = audit_corpus(ec_corpus, source_filter="host-ec", writers_quiesced=True)
    by_k = {(f["kind"], f["session_id"]): f for f in ec_res["findings"]}
    assert by_k[("live_archive_overlap_identical", "sess-wt")]["action"] is None
    assert (
        by_k[("live_archive_overlap_identical", "sess-wt")]["settle_reason"]
        == "worktree_state_protected"
    )
    assert ("archive_read_error", "") in by_k
    assert ("same_store_format_overlap_unverified", "sess-uv") in by_k
    uv_arcs = by_k[("same_store_format_overlap_unverified", "sess-uv")]["details"]["archives"]
    assert set(uv_arcs) == {"sess-uv.tar.gz", "sess-uv.zip"}
    # sess-wt.zip has 3 files (events.jsonl, workspace.yaml, worktree-state marker) -> 3 opens!
    assert member_opens == 3


def test_round13_casefold_policy_isolation_streaming_tar_and_audit_resilience(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from agent_logger import corpus_audit_fs
    from agent_logger.sync.analytics_hook import _hub_ref_admitted

    # 1. Case-insensitive store groups Session.tar.gz + session.zip & matches sidecars
    ci_corpus = tmp_path / "ci_corpus"
    ci_arc = ci_corpus / "host-ci" / "archived"
    ci_stage = tmp_path / "_ci_stage"
    s_ci = _make_live_session(ci_stage, "Session-CI", _sample_events("Session-CI"), age_hours=72)
    sessions.archive_session(s_ci, ci_arc, codec="targz")
    # Write a divergent second format differing only in filename case
    s_ci_div = _make_live_session(
        tmp_path / "_ci_stage2",
        "session-ci",
        _sample_events("session-ci", legacy_assistant_usage=True),
        age_hours=72,
    )
    sessions.get_codec("zip").archive_dir(s_ci_div, ci_arc / "session-ci.zip")
    monkeypatch.setattr(analytics_archive_io, "store_is_case_insensitive", lambda _p: True)
    monkeypatch.setattr("agent_logger.corpus_audit.store_is_case_insensitive", lambda _p: True)
    ci_daily = compile_daily_analytics(
        out_dir=tmp_path / "ci_out", corpus_root=ci_corpus, machine="host-ci"
    )
    assert any("divergent session archive representations" in e for e in ci_daily["errors"])
    ci_audit = audit_corpus(ci_corpus, source_filter="host-ci")
    assert ci_audit["finding_counts"].get("same_store_format_overlap_divergent") == 1
    assert ci_audit["finding_counts"].get("orphan_archive_sidecar", 0) == 0

    # 2. Policy error on one unreadable session rejects only that session (others still compile!)
    pol_corpus = tmp_path / "pol_corpus"
    pol_arc = pol_corpus / "host-pol" / "archived"
    s_ok = _make_live_session(
        tmp_path / "_p_ok", "sess-pol-ok", _sample_events("sess-pol-ok"), age_hours=72
    )
    (s_ok / "workspace.yaml").write_text("id: sess-pol-ok\nrepository: acme/good\n")
    sessions.archive_session(s_ok, pol_arc, codec="targz")
    s_bad = _make_live_session(
        tmp_path / "_p_bad", "sess-pol-bad", _sample_events("sess-pol-bad"), age_hours=72
    )
    sessions.archive_session(s_bad, pol_arc, codec="targz")
    (pol_arc / "sess-pol-bad.workspace.yaml").write_bytes(b"x" * (1024 * 1024 + 32))
    pol_cfg = SimpleNamespace(
        sync_repo_allowlist=["good"],
        sync_repo_denylist=[],
        sync_repo_allowlist_fail_closed=True,
        sync_require_repo_opt_in=False,
    )
    pol_errors: list[str] = []
    pol_out = compile_daily_analytics(
        out_dir=tmp_path / "pol_out",
        corpus_root=pol_corpus,
        machine="host-pol",
        session_filter=lambda ref: _hub_ref_admitted(ref, pol_cfg, errors=pol_errors),
    )
    assert pol_out["errors"] == []
    assert pol_out["sessions_included"] == 1
    assert len(pol_errors) == 1 and "sess-pol-bad" in pol_errors[0]

    # 3. Wrapped TAR with neither sidecar uses 1 TAR pass in read_workspace_and_origin_compat
    wtar_dir = tmp_path / "wtar_pol"
    ev_w = "\n".join(json.dumps(e) for e in _sample_events("sess-wtar")).encode() + b"\n"
    _make_wrapped_targz(
        wtar_dir / "sess-wtar.tar.gz",
        "sess-wtar",
        {
            "events.jsonl": ev_w,
            "workspace.yaml": b"id: sess-wtar\nrepository: acme/wrap-one\n",
            "origin.json": b'{"machine": "wrap-m"}',
        },
    )
    wtar_opens = 0
    orig_obt = session_codecs._open_bounded_tar

    @contextmanager
    def _cnt_obt(*args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal wtar_opens
        wtar_opens += 1
        with orig_obt(*args, **kwargs) as tf:
            yield tf

    monkeypatch.setattr(analytics_archive_io, "_open_bounded_tar", _cnt_obt)
    w_ref = sessions.SessionRef(
        id="sess-wtar", kind="archive", path=wtar_dir / "sess-wtar.tar.gz", store=wtar_dir
    )
    ws_w, org_w = analytics_io.read_workspace_and_origin_compat(w_ref)
    assert wtar_opens == 1
    assert ws_w["repository"] == "acme/wrap-one"
    assert org_w["machine"] == "wrap-m"

    # 4. Canonical unrotated TAR missing optional origin.json streams with 0 temp staging!
    stream_arc = tmp_path / "stream_arc"
    s_no_org = _make_live_session(
        tmp_path / "_no_org", "sess-no-org", _sample_events("sess-no-org"), age_hours=72
    )
    (s_no_org / "origin.json").write_text('{"machine": "embedded-origin"}', encoding="utf-8")
    sessions.archive_session(s_no_org, stream_arc, codec="targz")
    (stream_arc / "sess-no-org.origin.json").unlink()
    mkdtemp_n = 0
    orig_mk = tempfile.mkdtemp

    def _cnt_mk(*args: Any, **kwargs: Any) -> Any:
        nonlocal mkdtemp_n
        mkdtemp_n += 1
        return orig_mk(*args, **kwargs)

    monkeypatch.setattr(tempfile, "mkdtemp", _cnt_mk)
    doc_no_org = analyze_session(stream_arc / "sess-no-org.tar.gz")
    assert mkdtemp_n == 0
    assert doc_no_org["machine"] == "embedded-origin"
    assert doc_no_org["usage"]["totals"]["total_tokens"] == 4500

    # 5. _snapshot_tree counts empty directories incrementally against budget
    empty_tree = tmp_path / "empty_tree"
    empty_tree.mkdir()
    for i in range(6):
        (empty_tree / f"d{i}").mkdir()
    monkeypatch.setattr(corpus_audit_fs, "_MAX_TREE_FILES", 4)
    _, hit_limit, _ = corpus_audit_fs.snapshot_tree(empty_tree)
    assert hit_limit is True

    # 6. Stale size-mismatched sidecar fails agreement without hashing to EOF
    hashed_paths: list[Path] = []
    orig_hash = corpus_audit_fs.hash_regular_file

    def _spy_hash(path: Path, **kwargs: Any) -> Any:
        hashed_paths.append(path)
        return orig_hash(path, **kwargs)

    monkeypatch.setattr(corpus_audit_fs, "hash_regular_file", _spy_hash)
    sc_root = tmp_path / "sc_root"
    sc_root.mkdir()
    (sc_root / "sess-sc.workspace.yaml").write_bytes(b"z" * 500)
    ok_sc, mm_sc, _ = corpus_audit_fs.sidecars_agree_with_archive(
        sc_root, "sess-sc", {"workspace.yaml": session_codecs.ArchiveMemberDigest(10, "0" * 64)}
    )
    assert ok_sc is False and mm_sc == ["workspace.yaml"]
    assert hashed_paths == []

    # 7. Live dir missing events.jsonl but retaining events.1.jsonl -> broken_journal_chain,
    #    pending_replacement_recovery gates wrapped repack & missing sidecar, NotImplementedError
    #    and deeply nested JSON RecursionError are handled without aborting audit!
    res_corpus = tmp_path / "res_corpus"
    res_host = res_corpus / "host-res"
    res_ss = res_host / "session-state"
    res_arc = res_host / "archived"
    # Rotated-only live dir (lost head events.jsonl)
    lost_head = res_ss / "sess-lost-head"
    lost_head.mkdir(parents=True)
    (lost_head / "events.1.jsonl").write_text('{"type":"session.start"}\n', encoding="utf-8")
    # Deeply nested JSON prefix -> RecursionError caught as malformed record
    deep_dir = res_ss / "sess-deep"
    deep_dir.mkdir(parents=True)
    (deep_dir / "events.jsonl").write_text(("[" * 2500) + ("]" * 2500) + "\n", encoding="utf-8")
    # Wrapped archive + missing-sidecar canonical archive with pending replacement
    _make_wrapped_zip(
        res_arc / "sess-pend-w.zip",
        "sess-pend-w",
        {"events.jsonl": ev_w, "workspace.yaml": b"id: sess-pend-w\n"},
    )
    s_pm = _make_live_session(tmp_path / "_pm", "sess-pend-sc", _sample_events("sess-pend-sc"))
    sessions.archive_session(s_pm, res_arc, codec="targz")
    _set_tree_age(res_arc / "sess-pend-sc.tar.gz", age_hours=72)
    (res_arc / "sess-pend-sc.workspace.yaml").unlink()
    ((res_host / ".session-sync-replacement") / "tx-act.active").mkdir(parents=True)
    # Unsupported ZIP raising NotImplementedError
    (res_arc / "sess-unsup.zip").write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    orig_audit_sp = analytics_archive_io.audit_archive_single_pass

    def _raise_ni(archive: Path, session_id: str) -> Any:
        if archive.name == "sess-unsup.zip":
            raise NotImplementedError("compression type 99")
        return orig_audit_sp(archive, session_id)

    monkeypatch.setattr("agent_logger.corpus_audit.audit_archive_single_pass", _raise_ni)
    res_audit = audit_corpus(res_corpus, source_filter="host-res", writers_quiesced=True)
    by_rk = {(f["kind"], f["session_id"]): f for f in res_audit["findings"]}
    assert ("broken_journal_chain", "sess-lost-head") in by_rk
    assert by_rk[("broken_journal_chain", "sess-lost-head")]["details"]["missing_head"] == (
        "events.jsonl"
    )
    assert ("archive_read_error", "sess-unsup") in by_rk
    assert by_rk[("wrapped_archive", "sess-pend-w")]["settled"] is False
    assert (
        by_rk[("wrapped_archive", "sess-pend-w")]["settle_reason"]
        == "pending_replacement_recovery"
    )
    assert by_rk[("missing_archive_sidecar", "sess-pend-sc")]["settled"] is False
    assert (
        by_rk[("missing_archive_sidecar", "sess-pend-sc")]["settle_reason"]
        == "pending_replacement_recovery"
    )


def test_round14_missing_head_adjacent_ue_ws_day_bounded_body_warm_policy_and_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from agent_logger.journal_chain import segment_number
    from agent_logger.sync.analytics_hook import _hub_ref_admitted

    # 1. Overlong segment_number returns None without ValueError
    assert segment_number(f"events.{'9' * 5000}.jsonl") is None

    # 2. Archive missing events.jsonl with adjacent <id>.usage-evidence.json:
    #    retains usage evidence AND marks limits.complete=False (not journal_capped)!
    adj_arc = tmp_path / "adj_arc"
    adj_arc.mkdir()
    no_head_zip = adj_arc / "sess-nohead.zip"
    with zipfile.ZipFile(no_head_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("workspace.yaml", b"id: sess-nohead\n")
    (adj_arc / "sess-nohead.usage-evidence.json").write_text(
        json.dumps({
            "records": [{
                "source": "session-store",
                "values": {
                    "model": "model-alpha",
                    "input_tokens": 333,
                    "output_tokens": 77,
                    "created_at": "2026-12-15T10:00:05Z",
                },
            }]
        }),
        encoding="utf-8",
    )
    doc_nh = analyze_session(no_head_zip)
    assert doc_nh["accounting_source"] == "usage-evidence"
    assert doc_nh["usage"]["totals"]["total_tokens"] == 410
    assert doc_nh["limits"]["complete"] is False
    assert doc_nh["limits"]["journal_capped"] is False

    # 3. Canonical TAR missing workspace.yaml sidecar prepares workspace BEFORE replay
    #    so untimestamped turns bucket into workspace created_at day (not "unknown")!
    ws_arc = tmp_path / "ws_arc"
    ws_arc.mkdir()
    ws_tar = ws_arc / "sess-ws-day.tar.gz"
    untimestamped_ev = (
        json.dumps({"type": "assistant.turn_start", "data": {"turnId": "t1"}})
        + "\n"
        + json.dumps({
            "type": "assistant.usage",
            "data": {
                "apiCallId": "c1",
                "model": "model-alpha",
                "inputTokens": 100,
                "outputTokens": 50,
            },
        })
        + "\n"
    ).encode()
    ws_yaml = (
        b"id: sess-ws-day\n"
        b"created_at: 2026-12-14T12:00:00Z\n"
        b"updated_at: 2026-12-14T12:05:00Z\n"
    )
    with tarfile.open(ws_tar, "w:gz") as tf:
        for mname, data in (("events.jsonl", untimestamped_ev), ("workspace.yaml", ws_yaml)):
            mi = tarfile.TarInfo(name=mname)
            mi.size = len(data)
            tf.addfile(mi, io.BytesIO(data))
    doc_wsd = analyze_session(ws_tar)
    assert doc_wsd["start_day"] == "2026-12-14"
    assert "2026-12-14" in doc_wsd["by_day"]
    assert "unknown" not in doc_wsd["by_day"]
    assert doc_wsd["turns"]["wall_duration_ms"] == 300_000.0

    # 4. Leading attachment before rotated TAR members routes straight to 1 staging pass!
    lead_arc = tmp_path / "lead_arc"
    lead_arc.mkdir()
    lead_tar = lead_arc / "sess-lead-att.tar.gz"
    evs_l = _sample_events("sess-lead-att")
    seg1_b = (json.dumps(evs_l[0]) + "\n" + json.dumps(evs_l[1]) + "\n").encode()
    head_b = (
        json.dumps({"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}})
        + "\n"
        + "\n".join(json.dumps(e) for e in evs_l[2:])
        + "\n"
    ).encode()
    with tarfile.open(lead_tar, "w:gz") as tf:
        for mname, data in (
            ("attachments/big.bin", b"A" * 65536),
            ("events.1.jsonl", seg1_b),
            ("events.jsonl", head_b),
        ):
            mi = tarfile.TarInfo(name=mname)
            mi.size = len(data)
            tf.addfile(mi, io.BytesIO(data))
    (lead_arc / "sess-lead-att.workspace.yaml").write_text("id: sess-lead-att\n")
    (lead_arc / "sess-lead-att.origin.json").write_text('{"machine": "host-lead"}')
    tar_pass_count = 0
    orig_obt2 = session_codecs._open_bounded_tar

    @contextmanager
    def _cnt_obt2(*args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal tar_pass_count
        tar_pass_count += 1
        with orig_obt2(*args, **kwargs) as tf:
            yield tf

    monkeypatch.setattr(analytics_archive_io, "_open_bounded_tar", _cnt_obt2)
    monkeypatch.setattr(session_codecs, "_open_bounded_tar", _cnt_obt2)
    doc_lead = analyze_session(lead_tar)
    assert doc_lead["provenance"]["journal_segments"] == 2
    assert tar_pass_count == 2  # 1 tiny header peek + 1 single staging pass (NO double decode!)

    # 5. Oversized body line after prefix is discarded in chunks, sets limits.complete=False,
    #    and replay continues cleanly with subsequent valid records!
    body_ss = tmp_path / "body_ss"
    s_body = _make_live_session(body_ss, "sess-bigbody", _sample_events("sess-bigbody"))
    evs_b = _sample_events("sess-bigbody")
    huge_mid = json.dumps({"type": "user.message", "data": {"content": "M" * 800}})
    tail_lines = "\n".join(json.dumps(e) for e in evs_b[2:])
    (s_body / "events.jsonl").write_text(
        json.dumps(evs_b[0]) + "\n" + huge_mid + "\n" + tail_lines + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("agent_logger.journal_chain._MAX_REPLAY_PREFIX_LINE_CHARS", 600)
    doc_body = analyze_session(s_body)
    assert doc_body["limits"]["complete"] is False
    assert doc_body["limits"]["journal_capped"] is True
    assert doc_body["usage"]["totals"]["total_tokens"] == 4500

    # 6. Warm policy metadata cache (on POSIX) avoids re-decompressing unchanged TARs missing
    #    sidecars, persists ONLY minimal selector fields (never free-text summary), skips reuse
    #    on Windows, tolerates invalid UTF-8 caches, and fails closed on origin RecursionError!
    from agent_logger.sync import analytics_hook

    warm_arc = tmp_path / "warm_arc"
    s_wm = _make_live_session(
        tmp_path / "_wm",
        "sess-warm",
        _sample_events("sess-warm"),
        workspace_summary="private-secret-summary",
    )
    (s_wm / "workspace.yaml").write_text(
        "id: sess-warm\nrepository: acme/warm-repo\nsummary: private-secret-summary\n"
    )
    sessions.archive_session(s_wm, warm_arc, codec="targz")
    (warm_arc / "sess-warm.workspace.yaml").unlink()
    wm_ref = sessions.SessionRef(
        id="sess-warm", kind="archive", path=warm_arc / "sess-warm.tar.gz", store=warm_arc
    )
    mcache: dict[str, dict[str, Any]] = {}
    tar_pass_count = 0
    cfg_allow = SimpleNamespace(
        sync_repo_allowlist=["warm-repo"], sync_repo_denylist=[],
        sync_repo_allowlist_fail_closed=True, sync_require_repo_opt_in=False,
    )
    cfg_deny = SimpleNamespace(
        sync_repo_allowlist=[], sync_repo_denylist=["warm-repo"],
        sync_repo_allowlist_fail_closed=False, sync_require_repo_opt_in=False,
    )
    monkeypatch.setattr(analytics_hook, "_POLICY_CACHE_RELIABLE_CTIME", True)
    assert _hub_ref_admitted(wm_ref, cfg_allow, meta_cache=mcache) is True
    assert tar_pass_count == 1
    assert "private-secret-summary" not in json.dumps(mcache)
    assert _hub_ref_admitted(wm_ref, cfg_deny, meta_cache=mcache) is False
    assert tar_pass_count == 1  # ZERO extra TAR decompressions on warm POSIX cache hit!
    # Unreliable ctime (Windows) skips policy cache reuse
    monkeypatch.setattr(analytics_hook, "_POLICY_CACHE_RELIABLE_CTIME", False)
    assert _hub_ref_admitted(wm_ref, cfg_allow, meta_cache=mcache) is True
    assert tar_pass_count == 2
    # Invalid UTF-8 policy cache file degrades to cache miss
    bad_utf8_cache = tmp_path / "bad-utf8-cache.json"
    bad_utf8_cache.write_bytes(b"\xff\xfe\xfd")
    assert analytics_hook._load_policy_meta_cache(bad_utf8_cache) == {}
    # Deeply nested origin.json fails closed in policy (even when workspace matches allowlist!)
    rec_arc = tmp_path / "rec_arc"
    s_rec = _make_live_session(tmp_path / "_rec", "sess-rec", _sample_events("sess-rec"))
    (s_rec / "workspace.yaml").write_text("id: sess-rec\nrepository: acme/warm-repo\n")
    sessions.archive_session(s_rec, rec_arc, codec="targz")
    (rec_arc / "sess-rec.origin.json").write_text(("[" * 2500) + ("]" * 2500), encoding="utf-8")
    rec_ref = sessions.SessionRef(
        id="sess-rec", kind="archive", path=rec_arc / "sess-rec.tar.gz", store=rec_arc
    )
    assert _hub_ref_admitted(rec_ref, cfg_allow) is False

    # 7. Audit: rotated-only live dir & rotated-only wrapped/canonical archives emit
    #    broken_journal_chain with missing_head; adjacent usage-evidence mismatch blocks
    #    live retirement; mixed live/archived case rules still match exact-spelling overlaps!
    r14_corpus = tmp_path / "r14_corpus"
    r14_ss = r14_corpus / "host-r14" / "session-state"
    r14_arc = r14_corpus / "host-r14" / "archived"
    s_ov = _make_live_session(
        tmp_path / "_r14", "sess-r14", _sample_events("sess-r14"), age_hours=72
    )
    sessions.archive_session(s_ov, r14_arc, codec="targz")
    (r14_arc / "sess-r14.workspace.yaml").rename(r14_arc / "sess-r14.WORKSPACE.YAML")
    lh = r14_ss / "sess-r14"
    lh.mkdir(parents=True)
    (lh / "events.1.jsonl").write_text('{"type":"session.start"}\n', encoding="utf-8")
    # Rotated-only wrapped archive (no events.jsonl)
    _make_wrapped_zip(
        r14_arc / "sess-rot-only-w.zip",
        "sess-rot-only-w",
        {"events.1.jsonl": b'{"type":"session.start"}\n'},
    )
    # Identical live/archive overlap with divergent adjacent <id>.usage-evidence.json
    s_ue_ov = _make_live_session(r14_ss, "Session-UE", _sample_events("Session-UE"), age_hours=72)
    sessions.archive_session(s_ue_ov, r14_arc, codec="targz")
    _set_tree_age(s_ue_ov, age_hours=72)
    _set_tree_age(r14_arc / "Session-UE.tar.gz", age_hours=72)
    _set_tree_age(r14_arc / "Session-UE.workspace.yaml", age_hours=72)
    (r14_arc / "Session-UE.usage-evidence.json").write_text('{"records": []}', encoding="utf-8")
    _set_tree_age(r14_arc / "Session-UE.usage-evidence.json", age_hours=72)

    monkeypatch.setattr("agent_logger.corpus_audit.store_is_case_insensitive", lambda _p: True)
    r14_audit = audit_corpus(r14_corpus, source_filter="host-r14", writers_quiesced=True)
    by_r14 = {(f["kind"], f["session_id"]): f for f in r14_audit["findings"]}
    assert ("broken_journal_chain", "sess-r14") in by_r14
    assert ("live_archive_overlap_divergent", "sess-r14") in by_r14
    assert ("missing_archive_sidecar", "sess-r14") not in by_r14
    assert ("broken_journal_chain", "sess-rot-only-w") in by_r14
    assert by_r14[("broken_journal_chain", "sess-rot-only-w")]["details"]["missing_head"] == (
        "events.jsonl"
    )
    assert ("live_archive_overlap_divergent", "Session-UE") in by_r14
    assert (
        by_r14[("live_archive_overlap_divergent", "Session-UE")]["details"]["mismatched_sidecars"]
        == ["usage-evidence.json"]
    )
    # Mixed case configuration (live CI=True, archived CI=False) still detects exact overlap!
    monkeypatch.setattr(
        "agent_logger.corpus_audit.store_is_case_insensitive",
        lambda p: p.name == "session-state",
    )
    r14_mixed = audit_corpus(r14_corpus, source_filter="host-r14", writers_quiesced=True)
    by_mix = {(f["kind"], f["session_id"]): f for f in r14_mixed["findings"]}
    assert ("live_archive_overlap_divergent", "Session-UE") in by_mix

    # 8. Group archives before live shadowing (mixed CS live + CI archived -> no double count)
    #    and headless non-journal dir hitting scan budget emits unverified_live_dir!
    mc_corpus = tmp_path / "mc_corpus"
    mc_ss = mc_corpus / "host-mc" / "session-state"
    mc_arc = mc_corpus / "host-mc" / "archived"
    s_mc = _make_live_session(mc_ss, "Session-MC", _sample_events("Session-MC"), age_hours=72)
    sessions.archive_session(s_mc, mc_arc, codec="targz")
    sessions.get_codec("zip").archive_dir(s_mc, mc_arc / "session-mc.zip")
    monkeypatch.setattr(
        analytics_archive_io,
        "store_is_case_insensitive",
        lambda p: p.name == "archived",
    )
    monkeypatch.setattr(
        analytics_daily,
        "store_is_case_insensitive",
        lambda p: p.name == "archived",
    )
    mc_daily = compile_daily_analytics(
        out_dir=tmp_path / "mc_out", corpus_root=mc_corpus, machine="host-mc"
    )
    assert mc_daily["errors"] == []
    assert mc_daily["sessions_included"] == 1

    # Headless non-journal dir exceeding entry budget -> unverified_live_dir, NOT broken chain!
    noisy_dir = mc_ss / "sess-noisy-headless"
    noisy_dir.mkdir(parents=True)
    for idx in range(5):
        (noisy_dir / f"junk-{idx}.txt").write_text("x", encoding="utf-8")
    monkeypatch.setattr("agent_logger.corpus_audit._MAX_TREE_FILES", 3)
    mc_audit = audit_corpus(mc_corpus, source_filter="host-mc")
    by_mc = {(f["kind"], f["session_id"]): f for f in mc_audit["findings"]}
    assert ("unverified_live_dir", "sess-noisy-headless") in by_mc
    assert ("broken_journal_chain", "sess-noisy-headless") not in by_mc
    assert mc_audit["sources"][0]["broken_journal_chains"] == 0

    # 9. Matching headless ZIP + TAR.GZ pair does NOT drop unrelated sessions in daily analytics,
    #    and oversized first line in canonical TAR still replays later valid usage records!
    hl_corpus = tmp_path / "hl_corpus"
    hl_arc = hl_corpus / "host-hl" / "archived"
    hl_arc.mkdir(parents=True)
    with zipfile.ZipFile(hl_arc / "sess-hl.zip", "w") as zf:
        zf.writestr("workspace.yaml", b"id: sess-hl\n")
    with tarfile.open(hl_arc / "sess-hl.tar.gz", "w:gz") as tf:
        mi = tarfile.TarInfo(name="workspace.yaml")
        mi.size = len(b"id: sess-hl\n")
        tf.addfile(mi, io.BytesIO(b"id: sess-hl\n"))
    (hl_arc / "sess-hl.usage-evidence.json").write_text(
        json.dumps({
            "records": [{
                "source": "session-store",
                "values": {
                    "model": "model-alpha",
                    "input_tokens": 50,
                    "output_tokens": 25,
                    "created_at": "2026-12-15T10:00:05Z",
                },
            }]
        }),
        encoding="utf-8",
    )
    hl_res = compile_daily_analytics(
        out_dir=tmp_path / "hl_out", corpus_root=hl_corpus, machine="host-hl"
    )
    assert hl_res["errors"] == []
    assert hl_res["sessions_included"] == 1
    assert hl_res["totals"]["total_tokens"] == 75

    # Oversized first line in canonical TAR stream drains cleanly & keeps later usage record!
    ov_tar = hl_arc / "sess-ov-first.tar.gz"
    ov_body = (
        ("{" + ("Q" * 900) + "}\n")
        + json.dumps({"type": "user.message", "checkpoint": True, "data": {"content": "skip"}})
        + "\n"
        + "\n".join(json.dumps(e) for e in _sample_events("sess-ov-first")[2:])
        + "\n"
    ).encode()
    with tarfile.open(ov_tar, "w:gz") as tf:
        mi = tarfile.TarInfo(name="events.jsonl")
        mi.size = len(ov_body)
        tf.addfile(mi, io.BytesIO(ov_body))
    (hl_arc / "sess-ov-first.workspace.yaml").write_text("id: sess-ov-first\n")
    (hl_arc / "sess-ov-first.origin.json").write_text('{"machine": "host-hl"}')
    monkeypatch.setattr("agent_logger.journal_chain._MAX_PREFIX_LINE_CHARS", 128)
    monkeypatch.setattr("agent_logger.journal_chain._MAX_REPLAY_PREFIX_LINE_CHARS", 600)
    doc_ovf = analyze_session(ov_tar)
    assert doc_ovf["limits"]["complete"] is False
    assert doc_ovf["turns"]["user_messages"] == 0
    assert doc_ovf["usage"]["totals"]["total_tokens"] == 4500

    # 10. Headless wrapped ZIP & TAR.GZ (events.1.jsonl + usage-evidence.json, no events.jsonl):
    #     analytics recognizes wrapper and recovers usage evidence (with limits.complete=False),
    #     while audit still flags broken_journal_chain with missing_head (not repackable)!
    hw_ue = json.dumps({
        "records": [{
            "source": "session-store",
            "values": {
                "model": "model-alpha",
                "input_tokens": 111,
                "output_tokens": 22,
                "created_at": "2026-12-15T10:00:05Z",
            },
        }]
    }).encode()
    hw_files = {
        "events.1.jsonl": b'{"type":"session.start"}\n',
        "usage-evidence.json": hw_ue,
        "workspace.yaml": b"id: sess-hw\nrepository: acme/hw\n",
    }
    hw_zip = hl_arc / "sess-hw-z.zip"
    hw_tar = hl_arc / "sess-hw-t.tar.gz"
    _make_wrapped_zip(hw_zip, "sess-hw-z", hw_files)
    _make_wrapped_targz(hw_tar, "sess-hw-t", hw_files)
    for hw_path in (hw_zip, hw_tar):
        doc_hw = analyze_session(hw_path)
        assert doc_hw["accounting_source"] == "usage-evidence"
        assert doc_hw["usage"]["totals"]["total_tokens"] == 133
        assert doc_hw["repository"] == "acme/hw"
        assert doc_hw["limits"]["complete"] is False
    hw_audit = audit_corpus(hl_corpus, source_filter="host-hl", writers_quiesced=True)
    by_hw = {(f["kind"], f["session_id"]): f for f in hw_audit["findings"]}
    assert ("broken_journal_chain", "sess-hw-z") in by_hw
    assert ("broken_journal_chain", "sess-hw-t") in by_hw
    assert ("wrapped_archive", "sess-hw-z") not in by_hw
    assert ("wrapped_archive", "sess-hw-t") not in by_hw
