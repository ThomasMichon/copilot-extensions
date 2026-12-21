"""Tests for historical corpus parity, read-only audit, and safe normalization."""

from __future__ import annotations

import io
import json
import math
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
from agent_logger.corpus_audit import platform_supports_acl_preservation
from agent_logger.corpus_normalize import (
    CORPUS_AUDIT_SCHEMA,
    CORPUS_NORMALIZE_SCHEMA,
    audit_corpus,
    normalize_corpus,
)
from agent_logger.sync.lock import sync_lock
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


def _make_wrapped_zip(
    dest: Path, session_id: str, files: dict[str, bytes], *, age_hours: float = 72.0
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files.items():
            zf.writestr(f"{session_id}/{rel}", data)
    _set_tree_age(dest, age_hours=age_hours)


def _make_wrapped_targz(
    dest: Path, session_id: str, files: dict[str, bytes], *, age_hours: float = 72.0
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tf:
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
    assert "Broken journal chains:** 2" in md
    assert "Unknown journal status:** 1" in md


def test_wrapped_archives_readable_by_analytics_before_apply(tmp_path: Path) -> None:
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

    # Readable directly BEFORE any mutating normalize --apply, with full attribution parity!
    before_z = analyze_session(zip_path)
    before_t = analyze_session(tar_path)
    assert before_z["usage"]["totals"]["calls"] == 1
    assert before_z["usage"]["totals"]["total_tokens"] == 4500
    assert before_z["repository"] == "acme/wrapped-repo"
    assert before_z["machine"] == "wrapped-host"
    assert before_z["branch"] == "feat/wrap"
    assert before_z["provenance"]["journal_segments"] == 1
    assert before_t["usage"]["totals"]["calls"] == 1
    assert before_t["repository"] == "acme/wrapped-tar"

    # Repack via --actions repack_wrapped_archive only (must NOT extract sidecars!)
    corpus = tmp_path / "corpus"
    c_arc = corpus / "host-w" / "archived"
    c_arc.mkdir(parents=True)
    _make_wrapped_zip(
        c_arc / "sess-wrap-z.zip",
        "sess-wrap-z",
        {"events.jsonl": ev_zip, "workspace.yaml": ws_zip, "origin.json": org_zip},
    )
    _make_wrapped_targz(
        c_arc / "sess-wrap-t.tar.gz",
        "sess-wrap-t",
        {"events.jsonl": ev_tar, "workspace.yaml": ws_tar},
    )

    res = normalize_corpus(
        corpus,
        apply=True,
        actions=["repack_wrapped_archive"],
        writers_quiesced=True,
    )
    if not platform_supports_acl_preservation():
        assert res["outcome_counts"] == {"skipped_permissions_not_preservable": 2}
        return
    assert res["outcome_counts"] == {"applied": 2}
    # Sidecars were NOT written because extract_missing_sidecars was not selected
    assert not (c_arc / "sess-wrap-z.workspace.yaml").exists()
    assert not (c_arc / "sess-wrap-t.workspace.yaml").exists()

    after_z = analyze_session(c_arc / "sess-wrap-z.zip")
    after_t = analyze_session(c_arc / "sess-wrap-t.tar.gz")
    assert after_z["usage"]["totals"] == before_z["usage"]["totals"]
    assert after_z["repository"] == before_z["repository"]
    assert after_z["machine"] == before_z["machine"]
    assert after_t["usage"]["totals"] == before_t["usage"]["totals"]
    assert after_t["repository"] == before_t["repository"]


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
    bad_dir = ss / "sess-badlink"
    bad_dir.mkdir(parents=True)
    _write_jsonl(
        bad_dir / "events.jsonl",
        [
            {
                "type": "session.journal_link",
                "data": {"previousFile": "/private/secret/path/leak.jsonl"},
            },
            *_sample_events("sess-badlink")[2:],
        ],
    )
    doc_bad = analyze_session(bad_dir)
    assert doc_bad["provenance"]["journal_chain_complete"] is False
    assert doc_bad["provenance"]["invalid_journal_predecessor"] == "invalid-journal-link"
    assert "secret" not in json.dumps(doc_bad)


def test_audit_and_normalize_dry_run_apply_and_idempotency(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-a"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Identical settled overlap (live + tar.gz)
    s_same = _make_live_session(ss, "sess-same", _sample_events("sess-same"), age_hours=72)
    sessions.archive_session(s_same, arc, codec="targz")
    _set_tree_age(s_same, age_hours=72)

    # 2. Divergent overlap (live has extra turn) -> NEVER retired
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

    # 3. Missing archive sidecars (valid single canonical archive, settled)
    stage = tmp_path / "_stage"
    s_sc = _make_live_session(
        stage, "sess-missing-sc", _sample_events("sess-missing-sc"), origin={"machine": "host-a"}
    )
    sessions.archive_session(s_sc, arc, codec="targz")
    _set_tree_age(arc / "sess-missing-sc.tar.gz", age_hours=72)
    (arc / "sess-missing-sc.workspace.yaml").unlink()
    (arc / "sess-missing-sc.origin.json").unlink()

    # 4. Divergent same-ID archive pair (.tar.gz != .zip) -> blocks sidecar repair & retirement!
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

    # 5. Stale adjacent sidecar disagrees with archive -> blocks live retirement!
    s_stale_sc = _make_live_session(
        ss, "sess-stale-sc", _sample_events("sess-stale-sc"), age_hours=72
    )
    sessions.archive_session(s_stale_sc, arc, codec="targz")
    (arc / "sess-stale-sc.workspace.yaml").write_text("id: stale-override\n", encoding="utf-8")
    _set_tree_age(s_stale_sc, age_hours=72)

    # 6. All orphan sidecars (selector + evidence) are reported read-only and preserved!
    orphan_ws = arc / "sess-gone.workspace.yaml"
    orphan_ws.write_text("id: sess-gone\n", encoding="utf-8")
    _set_tree_age(orphan_ws, age_hours=72)
    orphan_ev = arc / "sess-gone.usage-evidence.json"
    orphan_ev.write_text('{"records": []}', encoding="utf-8")
    _set_tree_age(orphan_ev, age_hours=72)
    orphan_rev = arc / "sess-gone.review-annotations.json"
    orphan_rev.write_text("[]", encoding="utf-8")
    _set_tree_age(orphan_rev, age_hours=72)

    # 7. Wrapped legacy .zip and .tar.gz archives (settled)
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

    # 8. Housekeeping dir inside session-state/ -> reported read-only, NEVER pruned!
    hk = ss / ".agent-worktrees-locks"
    hk.mkdir(parents=True)
    (hk / "abc.lock").write_text("", encoding="utf-8")
    _set_tree_age(hk, age_hours=72)

    # 9. Evidence-only live dir -> preserved
    ev_only = ss / "sess-ev-only"
    ev_only.mkdir(parents=True)
    (ev_only / "usage-evidence.json").write_text('{"records": []}', encoding="utf-8")

    # Audit is strictly read-only
    audit = audit_corpus(corpus, writers_quiesced=True)
    assert audit["schema"] == CORPUS_AUDIT_SCHEMA
    fc = audit["finding_counts"]
    assert fc["live_archive_overlap_identical"] == 1
    assert fc["live_archive_overlap_divergent"] == 3  # sess-div + sess-disagree + sess-stale-sc
    assert fc["same_store_format_overlap_divergent"] == 1
    assert fc["missing_archive_sidecar"] == 1  # sess-disagree blocked!
    assert fc["orphan_archive_sidecar"] == 1
    assert fc["orphan_evidence_sidecar"] == 2
    assert fc["wrapped_archive"] == 2
    assert fc["housekeeping_dir_in_session_state"] == 1
    assert fc["evidence_only_session"] == 1

    # Dry-run without writers_quiesced blocks all mutating actions
    dry_unquiesced = normalize_corpus(corpus, apply=False, writers_quiesced=False)
    assert dry_unquiesced["outcome_counts"]["would_skip_writers_not_quiesced"] == 4

    # Dry-run with writers_quiesced plans safe operations without writing
    dry = normalize_corpus(corpus, apply=False, writers_quiesced=True)
    assert dry["schema"] == CORPUS_NORMALIZE_SCHEMA
    assert dry["mode"] == "dry-run"
    assert dry["journal_path"] is None
    if platform_supports_acl_preservation():
        assert dry["outcome_counts"] == {"planned": 4}
    else:
        assert dry["outcome_counts"] == {
            "planned": 1,
            "would_skip_platform_unsupported": 3,
        }
    assert not (corpus / ".corpus-normalize-journal.jsonl").exists()

    # Apply pass 1: retires sess-same, extracts sess-missing-sc sidecars, repacks 2 wrapped
    applied = normalize_corpus(corpus, apply=True, writers_quiesced=True)
    assert applied["mode"] == "apply"
    if platform_supports_acl_preservation():
        assert applied["outcome_counts"] == {"applied": 4}
    else:
        assert applied["outcome_counts"] == {
            "applied": 1,
            "skipped_permissions_not_preservable": 3,
        }
    assert not s_same.exists()
    assert s_div.exists()
    assert s_pair1.exists()
    assert s_stale_sc.exists()  # stale adjacent sidecar prevented live retirement!
    assert not (arc / "sess-disagree.workspace.yaml").exists()
    assert orphan_ws.exists()  # orphan selector sidecar preserved read-only!
    assert orphan_ev.exists()
    assert orphan_rev.exists()
    assert hk.exists()
    assert ev_only.exists()
    if platform_supports_acl_preservation():
        assert (arc / "sess-missing-sc.workspace.yaml").is_file()
        assert (arc / "sess-missing-sc.origin.json").is_file()
        # Repacked archives don't extract sidecars until a separate pass
        assert not (arc / "sess-wrap-zip.workspace.yaml").exists()

        # Apply pass 2 extracts missing sidecars for the newly canonical archives
        _set_tree_age(arc / "sess-wrap-zip.zip", age_hours=72)
        _set_tree_age(arc / "sess-wrap-tar.tar.gz", age_hours=72)
        pass2 = normalize_corpus(corpus, apply=True, writers_quiesced=True)
        assert pass2["outcome_counts"] == {"applied": 2}
        assert (arc / "sess-wrap-zip.workspace.yaml").is_file()
        assert (arc / "sess-wrap-tar.workspace.yaml").is_file()

        # Journal recorded durable schema-tagged intent + outcome pairs with operation_id
        j_text = (corpus / ".corpus-normalize-journal.jsonl").read_text(encoding="utf-8")
        j_rows = [json.loads(line) for line in j_text.splitlines() if line.strip()]
        assert len(j_rows) == 12
        assert all(r["schema"] == "agent-logger.corpus-normalize-journal" for r in j_rows)
        assert all(isinstance(r.get("operation_id"), str) and r["operation_id"] for r in j_rows)
        assert sum(1 for r in j_rows if r["phase"] == "intent") == 6
        assert sum(1 for r in j_rows if r["phase"] == "outcome" and r["outcome"] == "applied") == 6

        # Idempotent third run
        third = normalize_corpus(corpus, apply=True, writers_quiesced=True)
        assert third["operations"] == []


def test_normalize_safety_rails_settle_locks_writers_races_and_journal(tmp_path: Path) -> None:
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

    # 3. Live overlap mutated during staging (rotated segment added) -> aborted!
    s_race = _make_live_session(ss, "sess-race", _sample_events("sess-race"), age_hours=72)
    sessions.archive_session(s_race, arc, codec="targz")
    _set_tree_age(s_race, age_hours=72)

    # 4. Recent wrapped archive -> stays untouched under min_settle_hours=24!
    ev_new = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-new")).encode() + b"\n"
    wrap_new = arc / "sess-wrap-new.zip"
    _make_wrapped_zip(wrap_new, "sess-wrap-new", {"events.jsonl": ev_new}, age_hours=0.1)

    # 5. Settled wrapped archive that mutates during staging -> aborted!
    ev_race = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-race")).encode() + b"\n"
    wrap_race = arc / "sess-wrap-race.zip"
    _make_wrapped_zip(wrap_race, "sess-wrap-race", {"events.jsonl": ev_race}, age_hours=72.0)

    # 6. Invalid journal locations / non-journal files fail BEFORE any mutation
    bad_journal = tmp_path / "journal-is-a-dir"
    bad_journal.mkdir()
    with pytest.raises(OSError):
        normalize_corpus(
            corpus, apply=True, writers_quiesced=True, journal_path=bad_journal
        )
    with pytest.raises(ValueError):
        normalize_corpus(
            corpus,
            apply=True,
            writers_quiesced=True,
            journal_path=arc / "not-allowed-inside-archived.jsonl",
        )
    not_a_journal = tmp_path / "unrelated.txt"
    not_a_journal.write_text("do not overwrite me\n", encoding="utf-8")
    with pytest.raises(ValueError):
        normalize_corpus(
            corpus, apply=True, writers_quiesced=True, journal_path=not_a_journal
        )
    assert not_a_journal.read_text(encoding="utf-8") == "do not overwrite me\n"

    # 7. Non-finite / negative min_settle_hours rejected
    for bad_hours in (math.nan, math.inf, -math.inf, -1.0):
        with pytest.raises(ValueError):
            audit_corpus(corpus, min_settle_hours=bad_hours)
        with pytest.raises(ValueError):
            normalize_corpus(corpus, min_settle_hours=bad_hours)

    # 8. Busy source rescue lock skips mutation cleanly
    with sync_lock(host / ".session-sync-rescue.lock", timeout=1, wait=False) as held:
        assert held
        busy_res = normalize_corpus(corpus, apply=True, writers_quiesced=True)
        assert all(op["outcome"] == "skipped_writer_busy" for op in busy_res["operations"])

    def _mutate_during_staging(action: str, target: Path) -> None:
        if action == "retire_identical_live_overlap" and target.name == "sess-race":
            (target / "events.1.jsonl").write_text('{"type":"late"}\n', encoding="utf-8")
        elif action == "repack_wrapped_archive" and target == wrap_race:
            new_ts = target.stat().st_mtime + 10.0
            os.utime(target, (new_ts, new_ts))

    res = normalize_corpus(
        corpus,
        apply=True,
        min_settle_hours=24.0,
        ignore_stale_locks=False,
        writers_quiesced=True,
        on_before_retire=_mutate_during_staging,
    )
    outcomes = {(op["session_id"], op["action"]): op["outcome"] for op in res["operations"]}
    assert outcomes[("sess-recent", "retire_identical_live_overlap")] == "skipped_not_settled"
    assert outcomes[("sess-locked", "retire_identical_live_overlap")] == "skipped_not_settled"
    assert outcomes[("sess-race", "retire_identical_live_overlap")] == "skipped_source_changed"
    if platform_supports_acl_preservation():
        assert outcomes[("sess-wrap-new", "repack_wrapped_archive")] == "skipped_not_settled"
        assert outcomes[("sess-wrap-race", "repack_wrapped_archive")] == "skipped_source_changed"
    else:
        assert (
            outcomes[("sess-wrap-new", "repack_wrapped_archive")]
            == "skipped_permissions_not_preservable"
        )
        assert (
            outcomes[("sess-wrap-race", "repack_wrapped_archive")]
            == "skipped_permissions_not_preservable"
        )

    assert s_recent.exists()
    assert s_locked.exists()
    assert s_race.exists()
    assert (s_race / "events.1.jsonl").is_file()
    assert wrap_new.is_file()
    assert wrap_race.is_file()
    assert not list(arc.glob(".*.repack.*.tmp"))


def test_normalize_refuses_worktree_state_protected_live_overlap(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-c"
    ss = host / "session-state"
    arc = host / "archived"

    s_wt = _make_live_session(ss, "sess-wt", _sample_events("sess-wt"), age_hours=72)
    sessions.archive_session(s_wt, arc, codec="targz")
    _set_tree_age(s_wt, age_hours=72)
    # Place marker on ancestor session-state/ so sess-wt files still match archive
    # 100%, exercising require_disposable_tree directly during apply!
    (ss / WORKTREE_STATE_MARKER).write_text('{"schema_version": 1}', encoding="utf-8")

    res = normalize_corpus(corpus, apply=True, writers_quiesced=True)
    assert s_wt.exists()
    wt_ops = [op for op in res["operations"] if op["session_id"] == "sess-wt"]
    assert wt_ops and wt_ops[0]["outcome"] == "skipped_worktree_state_protected"


def test_cli_corpus_audit_normalize_bad_args_and_corrupt_archive(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    corpus = tmp_path / "corpus"
    stage = tmp_path / "_stage"
    arc = corpus / "host-cli" / "archived"
    s_ok = _make_live_session(stage, "sess-cli-ok", _sample_events("sess-cli-ok"))
    sessions.archive_session(s_ok, arc, codec="targz")
    _set_tree_age(arc / "sess-cli-ok.tar.gz", age_hours=72)
    (arc / "sess-cli-ok.workspace.yaml").unlink()

    # Non-finite settle hours and empty --actions both exit 2
    assert cli_main(["corpus", "audit", "--root", str(corpus), "--min-settle-hours", "nan"]) == 2
    assert cli_main(["corpus", "normalize", "--root", str(corpus), "--actions", ""]) == 2
    capsys.readouterr()

    rc = cli_main(["corpus", "audit", "--root", str(corpus)])
    assert rc == 0
    audit_out = json.loads(capsys.readouterr().out)
    assert audit_out["finding_counts"]["missing_archive_sidecar"] == 1

    rc_dry = cli_main(["corpus", "normalize", "--root", str(corpus)])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["mode"] == "dry-run"
    assert not (arc / "sess-cli-ok.workspace.yaml").exists()

    rc_apply = cli_main(
        ["corpus", "normalize", "--root", str(corpus), "--apply", "--writers-quiesced"]
    )
    assert rc_apply == 0
    apply_out = json.loads(capsys.readouterr().out)
    if platform_supports_acl_preservation():
        assert apply_out["outcome_counts"] == {"applied": 1}
        assert (arc / "sess-cli-ok.workspace.yaml").is_file()
    else:
        assert apply_out["outcome_counts"] == {"skipped_permissions_not_preservable": 1}

    # Corrupt archive propagates to errors and exits 1 while still auditing healthy sessions
    (arc / "sess-corrupt.zip").write_bytes(b"not-a-zip")
    rc_corrupt = cli_main(["corpus", "audit", "--root", str(corpus)])
    assert rc_corrupt == 1
    corrupt_out = json.loads(capsys.readouterr().out)
    assert corrupt_out["finding_counts"]["archive_read_error"] == 1
    assert corrupt_out["errors"]

    # Explicit --dry-run (-n) works and is mutually exclusive with --apply
    rc_n = cli_main(["corpus", "normalize", "--root", str(corpus), "-n"])
    assert rc_n == 1  # corrupt archive present
    n_out = json.loads(capsys.readouterr().out)
    assert n_out["mode"] == "dry-run"
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["corpus", "normalize", "--root", str(corpus), "--dry-run", "--apply"])
    assert exc_info.value.code == 2


def test_rotated_wrapped_archives_mixed_daily_discovery_and_source_filter(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    arc = corpus / "host-good" / "archived"
    arc.mkdir(parents=True)

    # 1. Complete rotated wrapped .zip AND .tar.gz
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
    before = analyze_session(arc / "sess-wrap-rot.zip")
    assert before["usage"]["totals"]["calls"] == 1
    assert before["provenance"]["journal_segments"] == 2
    assert before["provenance"]["journal_chain_complete"] is True

    # 2. Broken rotated wrapped .tar.gz (missing events.1.jsonl)
    _make_wrapped_targz(
        arc / "sess-wrap-brk.tar.gz",
        "sess-wrap-brk",
        {"events.jsonl": head, "workspace.yaml": b"id: sess-wrap-brk\n"},
    )
    # 3. Logically identical canonical .tar.gz + wrapped .zip pair -> daily discovery accepts!
    stage = tmp_path / "_stage"
    s_mix = _make_live_session(stage, "sess-mix", _sample_events("sess-mix"))
    sessions.archive_session(s_mix, arc, codec="targz")
    mix_files = {
        p.name: p.read_bytes() for p in s_mix.iterdir() if p.is_file()
    }
    _make_wrapped_zip(arc / "sess-mix.zip", "sess-mix", mix_files)

    # 4. Unrelated broken sibling host with invalid .archive-source.json
    bad_host = corpus / "host-bad"
    bad_host.mkdir()
    (bad_host / ".archive-source.json").write_text("{not-json", encoding="utf-8")

    # --source host-good ignores host-bad discovery errors
    scoped = audit_corpus(corpus, source_filter="host-good", writers_quiesced=True)
    assert scoped["errors"] == []
    assert scoped["finding_counts"]["broken_journal_chain"] == 1
    assert scoped["finding_counts"]["same_store_format_overlap_identical"] == 1

    # Daily analytics discovers host-good with mixed canonical+wrapped pair cleanly!
    out_dir = tmp_path / "analytics"
    daily = compile_daily_analytics(out_dir=out_dir, corpus_root=corpus, machine="host-good")
    assert daily["errors"] == []
    assert daily["sessions_included"] == 3

    # Repack rotated wrapped zip and verify exact parity
    if platform_supports_acl_preservation():
        repack = normalize_corpus(
            corpus,
            apply=True,
            source_filter="host-good",
            actions=["repack_wrapped_archive"],
            writers_quiesced=True,
        )
        assert repack["outcome_counts"]["applied"] >= 1
        after = analyze_session(arc / "sess-wrap-rot.zip")
        assert after["usage"]["totals"] == before["usage"]["totals"]
        assert after["provenance"]["journal_segments"] == 2
        assert after["provenance"]["journal_chain_complete"] is True


def test_bidirectional_overlap_unterminated_journal_and_archive_worktree_guard(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-d"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Archive has extra rotated segment not present in live -> MUST NOT retire live!
    s_extra = _make_live_session(
        ss,
        "sess-extra-arc",
        _sample_events("sess-extra-arc"),
        age_hours=72,
        extra_files={"events.1.jsonl": '{"type":"old"}\n'},
    )
    sessions.archive_session(s_extra, arc, codec="targz")
    (s_extra / "events.1.jsonl").unlink()
    _set_tree_age(s_extra, age_hours=72)

    audit = audit_corpus(corpus, writers_quiesced=True)
    assert audit["finding_counts"]["live_archive_overlap_divergent"] == 1
    assert audit["finding_counts"].get("live_archive_overlap_identical", 0) == 0

    # 2. Unterminated existing journal (missing trailing \n) rejected BEFORE any mutation!
    j_no_nl = tmp_path / "unterminated.jsonl"
    j_no_nl.write_text(
        json.dumps({"schema": "agent-logger.corpus-normalize-journal", "phase": "intent"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="trailing newline"):
        normalize_corpus(corpus, apply=True, writers_quiesced=True, journal_path=j_no_nl)

    # 3. ordinary_publication guards sidecar repair inside a marked archived/ store
    (arc / "sess-extra-arc.workspace.yaml").unlink()
    (arc / WORKTREE_STATE_MARKER).write_text('{"schema_version": 1}', encoding="utf-8")
    res = normalize_corpus(
        corpus, apply=True, actions=["extract_missing_sidecars"], writers_quiesced=True
    )
    ops = [op for op in res["operations"] if op["action"] == "extract_missing_sidecars"]
    assert ops and ops[0]["outcome"] == "skipped_worktree_state_protected"
    assert not (arc / "sess-extra-arc.workspace.yaml").exists()


def test_same_size_same_mtime_replacement_and_grouped_source_isolation(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-win"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Atomic same-size, same-mtime replacement of events.jsonl during flush/before retire
    s_rep = _make_live_session(ss, "sess-rep", _sample_events("sess-rep"), age_hours=72)
    sessions.archive_session(s_rep, arc, codec="targz")
    _set_tree_age(s_rep, age_hours=72)

    def _replace_same_size_mtime(action: str, target: Path) -> None:
        if action != "retire_identical_live_overlap" or target.name != "sess-rep":
            return
        ev = target / "events.jsonl"
        orig = ev.read_bytes()
        st = ev.stat()
        # Same exact byte length, different content, identical mtime, new inode!
        swapped = orig.replace(b'"hi"', b'"yo"')
        assert len(swapped) == len(orig)
        tmp = target / ".events.swap"
        tmp.write_bytes(swapped)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp, ev)

    res = normalize_corpus(
        corpus,
        apply=True,
        source_filter="host-win",
        writers_quiesced=True,
        on_before_retire=_replace_same_size_mtime,
    )
    ops = [op for op in res["operations"] if op["session_id"] == "sess-rep"]
    assert ops and ops[0]["outcome"] == "skipped_source_changed"
    assert s_rep.exists()
    assert b'"yo"' in (s_rep / "events.jsonl").read_bytes()

    # 2. Grouped --source ignores broken sibling provider group (.codespaces file instead of dir)
    (corpus / ".codespaces").write_text("broken-non-dir-group", encoding="utf-8")
    ctr_ss = corpus / "host-win.containers" / "ctr-ok" / "session-state"
    _make_live_session(ctr_ss, "sess-ctr-ok", _sample_events("sess-ctr-ok"), age_hours=72)
    scoped_ctr = audit_corpus(
        corpus, source_filter="host-win.containers/ctr-ok", writers_quiesced=True
    )
    assert scoped_ctr["errors"] == []
    assert scoped_ctr["source_count"] == 1

    # 3. Conflicting wrapped ZIP + different canonical TAR -> dry-run MUST NOT plan repack
    ev_a = "\n".join(json.dumps(e) for e in _sample_events("sess-wconf")).encode() + b"\n"
    _make_wrapped_zip(arc / "sess-wconf.zip", "sess-wconf", {"events.jsonl": ev_a})
    stage = tmp_path / "_stage_wc"
    s_b = _make_live_session(
        stage, "sess-wconf", _sample_events("sess-wconf", legacy_assistant_usage=True)
    )
    sessions.get_codec("targz").archive_dir(s_b, arc / "sess-wconf.tar.gz")
    dry_wc = normalize_corpus(
        corpus, apply=False, source_filter="host-win", writers_quiesced=True
    )
    assert all(op["session_id"] != "sess-wconf" for op in dry_wc["operations"])

    # 4. Archive without workspace.yaml sidecar yields identical day buckets as with sidecar
    stage_ws = tmp_path / "_stage_ws"
    ev_nots = [
        {
            "type": "session.usage_record",
            "data": {
                "usage": {
                    "apiCallId": "c-nots",
                    "model": "model-alpha",
                    "inputTokens": 1000,
                    "outputTokens": 200,
                    "duration": 500,
                }
            },
        }
    ]
    s_nots = _make_live_session(stage_ws, "sess-nots", ev_nots)
    (s_nots / "workspace.yaml").write_text(
        "id: sess-nots\ncreated_at: 2026-12-11T09:00:00Z\nupdated_at: 2026-12-11T09:10:00Z\n",
        encoding="utf-8",
    )
    arc_ws = tmp_path / "arc_ws"
    sessions.archive_session(s_nots, arc_ws, codec="targz")
    with_sidecar = analyze_session(arc_ws / "sess-nots.tar.gz")
    (arc_ws / "sess-nots.workspace.yaml").unlink()
    without_sidecar = analyze_session(arc_ws / "sess-nots.tar.gz")
    assert without_sidecar["start_day"] == with_sidecar["start_day"] == "2026-12-11"
    assert without_sidecar["by_day"] == with_sidecar["by_day"]
    assert (
        without_sidecar["turns"]["wall_duration_ms"] == with_sidecar["turns"]["wall_duration_ms"]
    )


def test_inplace_rewrite_audit_drift_nested_meta_and_duplicate_tar(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-r6"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. In-place same-size, restored-mtime rewrite (same inode!) must abort retirement
    s_inp = _make_live_session(ss, "sess-inplace", _sample_events("sess-inplace"), age_hours=72)
    sessions.archive_session(s_inp, arc, codec="targz")
    _set_tree_age(s_inp, age_hours=72)

    def _rewrite_in_place(action: str, target: Path) -> None:
        if action != "retire_identical_live_overlap" or target.name != "sess-inplace":
            return
        ev = target / "events.jsonl"
        st = ev.stat()
        orig = ev.read_bytes()
        swapped = orig.replace(b'"hi"', b'"zz"')
        assert len(swapped) == len(orig)
        with ev.open("r+b") as fh:
            fh.write(swapped)
            fh.flush()
        os.utime(ev, ns=(st.st_atime_ns, st.st_mtime_ns))

    r_inp = normalize_corpus(
        corpus,
        apply=True,
        source_filter="host-r6",
        writers_quiesced=True,
        on_before_retire=_rewrite_in_place,
    )
    inp_ops = [op for op in r_inp["operations"] if op["session_id"] == "sess-inplace"]
    assert inp_ops and inp_ops[0]["outcome"] == "skipped_source_changed"
    assert s_inp.exists()
    assert b'"zz"' in (s_inp / "events.jsonl").read_bytes()

    # 2. Replacing BOTH live and archive with a different settled pair between audit & apply
    s_drift = _make_live_session(ss, "sess-drift", _sample_events("sess-drift"), age_hours=72)
    sessions.archive_session(s_drift, arc, codec="targz")
    _set_tree_age(s_drift, age_hours=72)

    def _swap_between_audit_and_apply(_audit: dict[str, Any]) -> None:
        v2_ev = {
            "type": "user.message",
            "timestamp": "2026-12-16T00:00:00Z",
            "data": {"content": "v2"},
        }
        extra = [*_sample_events("sess-drift"), v2_ev]
        _write_jsonl(s_drift / "events.jsonl", extra)
        _set_tree_age(s_drift, age_hours=72)
        sessions.archive_session(s_drift, arc, codec="targz")
        _set_tree_age(s_drift, age_hours=72)

    r_drift = normalize_corpus(
        corpus,
        apply=True,
        source_filter="host-r6",
        writers_quiesced=True,
        on_after_audit=_swap_between_audit_and_apply,
    )
    drift_ops = [op for op in r_drift["operations"] if op["session_id"] == "sess-drift"]
    assert drift_ops and drift_ops[0]["outcome"] == "skipped_source_changed"
    assert s_drift.exists()

    # 3. Canonical archive with nested files/workspace.yaml & empty sidecar workspace.yaml:
    #    must NOT adopt nested attachment metadata or override the present empty sidecar!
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
    # Overwrite sidecar with empty file (present sidecar must win over embedded!)
    (arc_nest / "sess-nest.workspace.yaml").write_text("", encoding="utf-8")
    doc_empty_sc = analyze_session(arc_nest / "sess-nest.tar.gz")
    assert doc_empty_sc["repository"] is None

    # Remove sidecar AND root workspace.yaml from a canonical archive -> nested attachment ignored!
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

    # 4. Rotated TAR with duplicate events.1.jsonl entry MUST be rejected by strict staging!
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


def test_wrapped_tar_with_sidecars_single_scan_and_pair_cache_hit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Wrapped TAR with BOTH sidecars present & usage-evidence-only accounting:
    #    must resolve <id>/usage-evidence.json in ONE bounded scan (no double scan!).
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
    tar_p = arc_dir / "sess-wrap-ue.tar.gz"
    _make_wrapped_targz(
        tar_p,
        "sess-wrap-ue",
        {"events.jsonl": ev_bare, "usage-evidence.json": ue_bytes},
    )
    (arc_dir / "sess-wrap-ue.workspace.yaml").write_text("id: sess-wrap-ue\n", encoding="utf-8")
    (arc_dir / "sess-wrap-ue.origin.json").write_text('{"machine": "host-u"}', encoding="utf-8")

    targz_codec = sessions.get_codec("targz")
    scan_calls = 0
    orig_stage = targz_codec.stage_members_bounded

    def _counting_stage(*args: Any, **kwargs: Any) -> Any:
        nonlocal scan_calls
        scan_calls += 1
        return orig_stage(*args, **kwargs)

    monkeypatch.setattr(targz_codec, "stage_members_bounded", _counting_stage)
    doc = analyze_session(tar_p)
    assert scan_calls == 1
    assert doc["accounting_source"] == "usage-evidence"
    assert doc["usage"]["totals"]["total_tokens"] == 1500

    # 2. Second daily compile on unchanged mixed canonical/wrapped pair performs 0 digest scans!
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

    # 3. Oversized metadata sidecar (> 1 MiB) fails cleanly instead of unbounded read
    (arc_dir / "sess-wrap-ue.workspace.yaml").write_bytes(b"a" * (1024 * 1024 + 16))
    with pytest.raises(ValueError, match="byte budget"):
        analyze_session(tar_p)
