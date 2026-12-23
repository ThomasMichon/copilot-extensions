"""Tests for settled-source corpus normalization, durable journaling, and race guards."""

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

from agent_logger import corpus_normalize, sessions
from agent_logger.__main__ import main as cli_main
from agent_logger.analytics import analyze_session
from agent_logger.corpus_audit_fs import (
    sidecars_agree_with_archive_hashed,
    snapshot_and_verify_archives,
)
from agent_logger.corpus_normalize import (
    CORPUS_AUDIT_SCHEMA,
    CORPUS_JOURNAL_SCHEMA,
    CORPUS_NORMALIZE_SCHEMA,
    audit_corpus,
    normalize_corpus,
)
from agent_logger.corpus_platform import (
    flush_regular_file,
    platform_supports_acl_preservation,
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
    dest: Path, session_id: str, files: dict[str, bytes], *, age_hours: float = 72.0
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tf:
        for rel, data in files.items():
            info = tarfile.TarInfo(name=f"{session_id}/{rel}")
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    _set_tree_age(dest, age_hours=age_hours)


def test_wrapped_repack_preserves_analytics_and_respects_action_filter(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    c_arc = corpus / "host-w" / "archived"
    c_arc.mkdir(parents=True)

    evs_z = _sample_events("sess-wrap-z")
    seg1 = "\n".join(json.dumps(e) for e in evs_z[:2]).encode() + b"\n"
    head = (
        "\n".join(
            json.dumps(e)
            for e in [
                {"type": "session.journal_link", "data": {"previousFile": "events.1.jsonl"}},
                *evs_z[2:],
            ]
        ).encode()
        + b"\n"
    )
    ws_zip = b"id: sess-wrap-z\nrepository: acme/wrapped-repo\nbranch: feat/wrap\n"
    org_zip = json.dumps({"machine": "wrapped-host"}).encode()
    _make_wrapped_zip(
        c_arc / "sess-wrap-z.zip",
        "sess-wrap-z",
        {
            "events.1.jsonl": seg1,
            "events.jsonl": head,
            "workspace.yaml": ws_zip,
            "origin.json": org_zip,
        },
    )

    ev_tar = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-t")).encode() + b"\n"
    ws_tar = b"id: sess-wrap-t\nrepository: acme/wrapped-tar\n"
    _make_wrapped_targz(
        c_arc / "sess-wrap-t.tar.gz",
        "sess-wrap-t",
        {"events.jsonl": ev_tar, "workspace.yaml": ws_tar},
    )

    before_z = analyze_session(c_arc / "sess-wrap-z.zip")
    before_t = analyze_session(c_arc / "sess-wrap-t.tar.gz")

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
    # Sidecars were NOT extracted because extract_missing_sidecars was not selected.
    assert not (c_arc / "sess-wrap-z.workspace.yaml").exists()
    assert not (c_arc / "sess-wrap-t.workspace.yaml").exists()

    after_z = analyze_session(c_arc / "sess-wrap-z.zip")
    after_t = analyze_session(c_arc / "sess-wrap-t.tar.gz")
    assert after_z["usage"]["totals"] == before_z["usage"]["totals"]
    assert after_z["repository"] == before_z["repository"]
    assert after_z["machine"] == before_z["machine"]
    assert after_z["provenance"]["journal_segments"] == 2
    assert after_z["provenance"]["journal_chain_complete"] is True
    assert after_t["usage"]["totals"] == before_t["usage"]["totals"]
    assert after_t["repository"] == before_t["repository"]


def test_normalize_dry_run_apply_idempotency_and_journal(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-a"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Identical settled overlap (live + tar.gz + aged archive & sidecar)
    s_same = _make_live_session(ss, "sess-same", _sample_events("sess-same"), age_hours=72)
    sessions.archive_session(s_same, arc, codec="targz")
    _set_tree_age(s_same, age_hours=72)
    _set_tree_age(arc, age_hours=72)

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

    # 4. Divergent same-ID archive pair (.tar.gz != .zip) -> blocks sidecar repair & retirement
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

    # 5. Stale adjacent sidecar disagrees with archive -> blocks live retirement
    s_stale_sc = _make_live_session(
        ss, "sess-stale-sc", _sample_events("sess-stale-sc"), age_hours=72
    )
    sessions.archive_session(s_stale_sc, arc, codec="targz")
    (arc / "sess-stale-sc.workspace.yaml").write_text("id: stale-override\n", encoding="utf-8")
    _set_tree_age(s_stale_sc, age_hours=72)

    # 6. Orphan sidecars (selector + evidence) are preserved read-only
    orphan_ws = arc / "sess-gone.workspace.yaml"
    orphan_ws.write_text("id: sess-gone\n", encoding="utf-8")
    orphan_ev = arc / "sess-gone.usage-evidence.json"
    orphan_ev.write_text('{"records": []}', encoding="utf-8")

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

    # 8. Conflicting wrapped ZIP + different canonical TAR -> never planned
    ev_wc = "\n".join(json.dumps(e) for e in _sample_events("sess-wconf")).encode() + b"\n"
    _make_wrapped_zip(arc / "sess-wconf.zip", "sess-wconf", {"events.jsonl": ev_wc})
    s_wc = _make_live_session(
        stage, "sess-wconf", _sample_events("sess-wconf", legacy_assistant_usage=True)
    )
    sessions.get_codec("targz").archive_dir(s_wc, arc / "sess-wconf.tar.gz")

    # 9. Housekeeping dir + evidence-only live dir -> preserved
    hk = ss / ".agent-worktrees-locks"
    hk.mkdir(parents=True)
    (hk / "abc.lock").write_text("", encoding="utf-8")
    ev_only = ss / "sess-ev-only"
    ev_only.mkdir(parents=True)
    (ev_only / "usage-evidence.json").write_text('{"records": []}', encoding="utf-8")
    _set_tree_age(arc, age_hours=72)

    # Dry-run without writers_quiesced blocks all mutating actions
    dry_unquiesced = normalize_corpus(corpus, apply=False, writers_quiesced=False)
    assert dry_unquiesced["outcome_counts"] == {"would_skip_writers_not_quiesced": 4}
    assert all(op["session_id"] != "sess-wconf" for op in dry_unquiesced["operations"])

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
    assert s_stale_sc.exists()
    assert not (arc / "sess-disagree.workspace.yaml").exists()
    assert orphan_ws.exists()
    assert orphan_ev.exists()
    assert hk.exists()
    assert ev_only.exists()

    if platform_supports_acl_preservation():
        assert (arc / "sess-missing-sc.workspace.yaml").is_file()
        assert (arc / "sess-missing-sc.origin.json").is_file()
        assert not (arc / "sess-wrap-zip.workspace.yaml").exists()

        # Pass 2 extracts missing sidecars for newly canonical archives once settled
        _set_tree_age(arc / "sess-wrap-zip.zip", age_hours=72)
        _set_tree_age(arc / "sess-wrap-tar.tar.gz", age_hours=72)
        pass2 = normalize_corpus(corpus, apply=True, writers_quiesced=True)
        assert pass2["outcome_counts"] == {"applied": 2}
        assert (arc / "sess-wrap-zip.workspace.yaml").is_file()
        assert (arc / "sess-wrap-tar.workspace.yaml").is_file()

        j_text = (corpus / ".corpus-normalize-journal.jsonl").read_text(encoding="utf-8")
        j_rows = [json.loads(line) for line in j_text.splitlines() if line.strip()]
        assert len(j_rows) == 12
        assert all(r["schema"] == CORPUS_JOURNAL_SCHEMA for r in j_rows)
        assert all(isinstance(r.get("operation_id"), str) and r["operation_id"] for r in j_rows)
        assert sum(1 for r in j_rows if r["phase"] == "intent") == 6
        assert sum(1 for r in j_rows if r["phase"] == "outcome" and r["outcome"] == "applied") == 6

        # Idempotent third pass
        third = normalize_corpus(corpus, apply=True, writers_quiesced=True)
        assert third["operations"] == []


def test_normalize_safety_rails_settle_locks_writers_races_and_journal(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-b"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Recent (unsettled) live overlap -> retained
    s_recent = _make_live_session(ss, "sess-recent", _sample_events("sess-recent"), age_hours=0.1)
    sessions.archive_session(s_recent, arc, codec="targz")
    _set_tree_age(arc, age_hours=72)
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

    # 3. Live overlap mutated during staging (rotated segment added) -> aborted
    s_race = _make_live_session(ss, "sess-race", _sample_events("sess-race"), age_hours=72)
    sessions.archive_session(s_race, arc, codec="targz")
    _set_tree_age(s_race, age_hours=72)
    _set_tree_age(arc, age_hours=72)

    # 4. Recent wrapped archive -> stays untouched under min_settle_hours=24
    ev_new = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-new")).encode() + b"\n"
    wrap_new = arc / "sess-wrap-new.zip"
    _make_wrapped_zip(wrap_new, "sess-wrap-new", {"events.jsonl": ev_new}, age_hours=0.1)

    # 5. Settled wrapped archive that mutates during staging -> aborted
    ev_race = "\n".join(json.dumps(e) for e in _sample_events("sess-wrap-race")).encode() + b"\n"
    wrap_race = arc / "sess-wrap-race.zip"
    _make_wrapped_zip(wrap_race, "sess-wrap-race", {"events.jsonl": ev_race}, age_hours=72.0)

    # 6. Invalid journal locations / non-journal / unterminated journal fail BEFORE any mutation
    bad_journal = tmp_path / "journal-is-a-dir"
    bad_journal.mkdir()
    with pytest.raises(OSError):
        normalize_corpus(corpus, apply=True, writers_quiesced=True, journal_path=bad_journal)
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
        normalize_corpus(corpus, apply=True, writers_quiesced=True, journal_path=not_a_journal)
    assert not_a_journal.read_text(encoding="utf-8") == "do not overwrite me\n"

    j_no_nl = tmp_path / "unterminated.jsonl"
    j_no_nl.write_text(
        json.dumps({"schema": CORPUS_JOURNAL_SCHEMA, "phase": "intent"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="trailing newline"):
        normalize_corpus(corpus, apply=True, writers_quiesced=True, journal_path=j_no_nl)

    # 7. Non-finite / negative min_settle_hours rejected
    for bad_hours in (math.nan, math.inf, -math.inf, -1.0):
        with pytest.raises(ValueError):
            normalize_corpus(corpus, min_settle_hours=bad_hours)

    # 8. Busy source rescue lock skips mutation cleanly
    with sync_lock(host / ".session-sync-rescue.lock", timeout=1, wait=False) as held:
        assert held
        busy_res = normalize_corpus(corpus, apply=True, writers_quiesced=True)
        assert all(op["outcome"] == "skipped_writer_busy" for op in busy_res["operations"])

    # 9. Pending .session-sync-replacement recovery blocks all apply mutations
    pending_tx = host / ".session-sync-replacement" / "tx-active.active"
    pending_tx.mkdir(parents=True)
    pend_res = normalize_corpus(corpus, apply=True, writers_quiesced=True)
    for op in pend_res["operations"]:
        if op["action"] == "retire_identical_live_overlap":
            assert op["outcome"] == "skipped_not_settled"
            assert op["details"]["reason"] == "pending_replacement_recovery"
        elif platform_supports_acl_preservation():
            assert op["outcome"] == "skipped_not_settled"
            assert op["details"]["reason"] == "pending_replacement_recovery"
    pending_tx.rmdir()
    (host / ".session-sync-replacement").rmdir()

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

    assert s_recent.exists()
    assert s_locked.exists()
    assert s_race.exists()
    assert (s_race / "events.1.jsonl").is_file()
    assert wrap_new.is_file()
    assert wrap_race.is_file()
    assert not list(arc.glob(".*.repack.*.tmp"))


def test_normalize_worktree_state_and_platform_acl_gating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-c"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Protected session-state/ refuses live retirement via require_disposable_tree
    s_wt = _make_live_session(ss, "sess-wt", _sample_events("sess-wt"), age_hours=72)
    sessions.archive_session(s_wt, arc, codec="targz")
    _set_tree_age(s_wt, age_hours=72)
    _set_tree_age(arc, age_hours=72)
    (ss / WORKTREE_STATE_MARKER).write_text('{"schema_version": 1}', encoding="utf-8")

    # Audit already classifies protected live overlap as read-only (action=None);
    # also test _retire_identical_live_overlap_apply directly under the marker.
    res_live = normalize_corpus(corpus, apply=True, writers_quiesced=True)
    assert s_wt.exists()
    assert all(op["session_id"] != "sess-wt" for op in res_live["operations"])
    direct_outcome, _ = corpus_normalize._retire_identical_live_overlap_apply(
        s_wt,
        arc,
        host,
        "sess-wt",
        now_ns=int(time.time() * 1_000_000_000),
        min_settle_ns=0,
        ignore_stale_locks=False,
        writers_quiesced=True,
    )
    assert direct_outcome == "skipped_worktree_state_protected"

    # 2. [Fix 2] Mock platform_supports_acl_preservation=True so ordinary_publication
    #    on archived/ is exercised even on platforms without os.listxattr (macOS).
    (arc / "sess-wt.workspace.yaml").unlink()
    (arc / WORKTREE_STATE_MARKER).write_text('{"schema_version": 1}', encoding="utf-8")
    monkeypatch.setattr(corpus_normalize, "platform_supports_acl_preservation", lambda: True)
    res_arc = normalize_corpus(
        corpus, apply=True, actions=["extract_missing_sidecars"], writers_quiesced=True
    )
    ops = [op for op in res_arc["operations"] if op["action"] == "extract_missing_sidecars"]
    assert ops and ops[0]["outcome"] == "skipped_worktree_state_protected"
    assert not (arc / "sess-wt.workspace.yaml").exists()

    # 3. Mock platform_supports_acl_preservation=False -> dry-run & apply both report
    #    platform unsupported for sidecar extraction and wrapped repack.
    (arc / WORKTREE_STATE_MARKER).unlink()
    ev_w = "\n".join(json.dumps(e) for e in _sample_events("sess-mac")).encode() + b"\n"
    _make_wrapped_zip(arc / "sess-mac.zip", "sess-mac", {"events.jsonl": ev_w})
    monkeypatch.setattr(corpus_normalize, "platform_supports_acl_preservation", lambda: False)
    dry_mac = normalize_corpus(corpus, apply=False, writers_quiesced=True)
    assert dry_mac["outcome_counts"] == {"would_skip_platform_unsupported": 2}
    apply_mac = normalize_corpus(corpus, apply=True, writers_quiesced=True)
    assert apply_mac["outcome_counts"] == {"skipped_permissions_not_preservable": 2}


def test_normalize_inplace_rewrite_audit_drift_and_preverify_raw_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-r6"
    ss = host / "session-state"
    arc = host / "archived"

    # 1. Atomic same-size, same-mtime replacement during retirement -> aborted
    s_rep = _make_live_session(ss, "sess-rep", _sample_events("sess-rep"), age_hours=72)
    sessions.archive_session(s_rep, arc, codec="targz")
    _set_tree_age(s_rep, age_hours=72)
    _set_tree_age(arc, age_hours=72)

    def _replace_same_size_mtime(action: str, target: Path) -> None:
        if action != "retire_identical_live_overlap" or target.name != "sess-rep":
            return
        ev = target / "events.jsonl"
        orig = ev.read_bytes()
        st = ev.stat()
        swapped = orig.replace(b'"hi"', b'"yo"')
        assert len(swapped) == len(orig)
        tmp = target / ".events.swap"
        tmp.write_bytes(swapped)
        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(tmp, ev)

    r_rep = normalize_corpus(
        corpus,
        apply=True,
        source_filter="host-r6",
        writers_quiesced=True,
        on_before_retire=_replace_same_size_mtime,
    )
    rep_ops = [op for op in r_rep["operations"] if op["session_id"] == "sess-rep"]
    assert rep_ops and rep_ops[0]["outcome"] == "skipped_source_changed"
    assert s_rep.exists()
    assert b'"yo"' in (s_rep / "events.jsonl").read_bytes()

    # 2. In-place same-size, restored-mtime rewrite (same inode!) -> aborted
    s_inp = _make_live_session(ss, "sess-inplace", _sample_events("sess-inplace"), age_hours=72)
    sessions.archive_session(s_inp, arc, codec="targz")
    _set_tree_age(s_inp, age_hours=72)
    _set_tree_age(arc, age_hours=72)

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

    # 3. Replacing BOTH live and archive between audit & apply -> aborted
    s_drift = _make_live_session(ss, "sess-drift", _sample_events("sess-drift"), age_hours=72)
    sessions.archive_session(s_drift, arc, codec="targz")
    _set_tree_age(s_drift, age_hours=72)
    _set_tree_age(arc, age_hours=72)

    def _swap_between_audit_and_apply(_audit: dict[str, Any]) -> None:
        v2_ev = {
            "type": "user.message",
            "timestamp": "2026-12-16T00:00:00Z",
            "data": {"content": "v2"},
        }
        _write_jsonl(s_drift / "events.jsonl", [*_sample_events("sess-drift"), v2_ev])
        _set_tree_age(s_drift, age_hours=72)
        sessions.archive_session(s_drift, arc, codec="targz")
        _set_tree_age(arc, age_hours=72)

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

    # 4. [Fix 1] Pre-verification raw hash capture inside snapshot_and_verify_archives
    #    detects an in-place same-size/same-mtime rewrite occurring during member_digests!
    stage = tmp_path / "_stage_hash"
    s_raw = _make_live_session(stage, "sess-raw", _sample_events("sess-raw"), age_hours=72)
    raw_arc_dir = tmp_path / "raw_arc"
    sessions.archive_session(s_raw, raw_arc_dir, codec="zip")
    zip_p = raw_arc_dir / "sess-raw.zip"
    zip_codec = sessions.get_codec("zip")
    orig_md = zip_codec.member_digests
    mutated = False

    def _mutate_after_prehash(path: Path) -> Any:
        nonlocal mutated
        digests = orig_md(path)
        if not mutated and path == zip_p:
            mutated = True
            st = path.stat()
            data = bytearray(path.read_bytes())
            data[-1] ^= 0x01  # same length, altered byte
            with path.open("r+b") as fh:
                fh.write(data)
                fh.flush()
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        return digests

    monkeypatch.setattr(zip_codec, "member_digests", _mutate_after_prehash)
    agree, _, _, _, raw_hashes = snapshot_and_verify_archives(
        raw_arc_dir, "sess-raw", capture_raw_hashes=True
    )
    assert mutated is True
    assert agree is False
    assert str(zip_p) in raw_hashes

    # Sidecar verification returns the exact verified SHA-256 directly from the verified read
    monkeypatch.setattr(zip_codec, "member_digests", orig_md)
    sc_arc_dir = tmp_path / "raw_arc_sc"
    sessions.archive_session(s_raw, sc_arc_dir, codec="targz")
    tar_digs = sessions.get_codec("targz").member_digests(sc_arc_dir / "sess-raw.tar.gz")
    ok_sc, mm_sc, st_sc, hashes_sc = sidecars_agree_with_archive_hashed(
        sc_arc_dir, "sess-raw", tar_digs
    )
    assert ok_sc is True
    assert mm_sc == []
    ws_path = sc_arc_dir / "sess-raw.workspace.yaml"
    assert ws_path in st_sc
    assert hashes_sc[str(ws_path)] == tar_digs["workspace.yaml"].sha256


def test_round8_mutator_hardening_settle_flush_retire_journal_and_cross_source_stamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = tmp_path / "corpus"

    # --- [Fix 7] Fresh archive OR fresh usage-evidence.json blocks live retirement ---
    host7 = corpus / "host-7"
    ss7 = host7 / "session-state"
    arc7 = host7 / "archived"
    ue_payload = json.dumps({"records": [{"source": "session-store", "values": {}}]})

    # 7a. Fresh archive (live aged 72h, archive aged 0.1h)
    s_fa = _make_live_session(
        ss7, "sess-fresh-arc", _sample_events("sess-fresh-arc"), age_hours=72
    )
    sessions.archive_session(s_fa, arc7, codec="targz")
    _set_tree_age(s_fa, age_hours=72)
    _set_tree_age(arc7 / "sess-fresh-arc.workspace.yaml", age_hours=72)
    _set_tree_age(arc7 / "sess-fresh-arc.tar.gz", age_hours=0.1)

    # 7b. Fresh usage-evidence.json sidecar (live & archive aged 72h, ue sidecar aged 0.1h)
    s_fue = _make_live_session(
        ss7,
        "sess-fresh-ue",
        _sample_events("sess-fresh-ue"),
        age_hours=72,
        extra_files={"usage-evidence.json": ue_payload},
    )
    sessions.archive_session(s_fue, arc7, codec="targz")
    (arc7 / "sess-fresh-ue.usage-evidence.json").write_text(ue_payload, encoding="utf-8")
    _set_tree_age(s_fue, age_hours=72)
    _set_tree_age(arc7 / "sess-fresh-ue.tar.gz", age_hours=72)
    _set_tree_age(arc7 / "sess-fresh-ue.workspace.yaml", age_hours=72)
    _set_tree_age(arc7 / "sess-fresh-ue.usage-evidence.json", age_hours=0.1)

    # 7c. Settled overlap where concurrent usage-evidence.json appears during flush/before retire
    s_cue = _make_live_session(
        ss7,
        "sess-race-ue",
        _sample_events("sess-race-ue"),
        age_hours=72,
        extra_files={"usage-evidence.json": ue_payload},
    )
    sessions.archive_session(s_cue, arc7, codec="targz")
    _set_tree_age(s_cue, age_hours=72)
    _set_tree_age(arc7 / "sess-race-ue.tar.gz", age_hours=72)
    _set_tree_age(arc7 / "sess-race-ue.workspace.yaml", age_hours=72)

    def _inject_ue_sidecar(action: str, target: Path) -> None:
        if action == "retire_identical_live_overlap" and target.name == "sess-race-ue":
            (arc7 / "sess-race-ue.usage-evidence.json").write_text(
                '{"records": [{"late": true}]}', encoding="utf-8"
            )

    res7 = normalize_corpus(
        corpus,
        apply=True,
        source_filter="host-7",
        writers_quiesced=True,
        on_before_retire=_inject_ue_sidecar,
    )
    ops7 = {op["session_id"]: op for op in res7["operations"]}
    assert ops7["sess-fresh-arc"]["outcome"] == "skipped_not_settled"
    assert ops7["sess-fresh-arc"]["details"]["reason"] == "recently_modified_archive"
    assert ops7["sess-fresh-ue"]["outcome"] == "skipped_not_settled"
    assert ops7["sess-fresh-ue"]["details"]["reason"] == "recently_modified_sidecar"
    assert ops7["sess-race-ue"]["outcome"] == "skipped_source_changed"
    assert s_fa.exists() and s_fue.exists() and s_cue.exists()

    # --- [Fix 8 & 9] Flush verified sidecars + pre-journaled .corpus-retire-<nonce> + audit ---
    host8 = corpus / "host-8"
    ss8 = host8 / "session-state"
    arc8 = host8 / "archived"
    s_ok = _make_live_session(
        ss8,
        "sess-flush",
        _sample_events("sess-flush"),
        age_hours=72,
        extra_files={"usage-evidence.json": ue_payload},
    )
    sessions.archive_session(s_ok, arc8, codec="targz")
    (arc8 / "sess-flush.usage-evidence.json").write_text(ue_payload, encoding="utf-8")
    _set_tree_age(s_ok, age_hours=72)
    _set_tree_age(arc8, age_hours=72)

    flushed_before_retire: list[Path] = []
    flushed_all: list[Path] = []

    def _recording_flush(path: Path) -> None:
        flushed_all.append(path)
        flush_regular_file(path)

    def _capture_flushed(_action: str, _target: Path) -> None:
        flushed_before_retire.extend(flushed_all)

    monkeypatch.setattr("agent_logger.corpus_normalize._flush_regular_file", _recording_flush)
    j8 = tmp_path / "journal-8.jsonl"
    res8 = normalize_corpus(
        corpus,
        apply=True,
        source_filter="host-8",
        writers_quiesced=True,
        journal_path=j8,
        on_before_retire=_capture_flushed,
    )
    assert res8["outcome_counts"] == {"applied": 1}
    assert not s_ok.exists()
    # Both the archive AND both verified sidecars were flushed BEFORE on_before_retire!
    assert (arc8 / "sess-flush.tar.gz") in flushed_before_retire
    assert (arc8 / "sess-flush.workspace.yaml") in flushed_before_retire
    assert (arc8 / "sess-flush.usage-evidence.json") in flushed_before_retire

    # Journal intent recorded the exact .corpus-retire-<nonce> destination BEFORE rename!
    j8_rows = [json.loads(line) for line in j8.read_text(encoding="utf-8").splitlines() if line]
    intent_rows = [r for r in j8_rows if r["phase"] == "intent"]
    assert len(intent_rows) == 1
    retire_dir_str = intent_rows[0]["retire_dir"]
    retire_target_str = intent_rows[0]["retire_target"]
    assert Path(retire_dir_str).parent == host8.resolve()
    assert Path(retire_dir_str).name.startswith(".corpus-retire-")
    assert Path(retire_target_str) == Path(retire_dir_str) / "sess-flush"

    # Abandoned .corpus-retire-* dir from a crashed run is detected by audit_corpus
    abandoned = host8 / ".corpus-retire-crashed01"
    (abandoned / "sess-stranded").mkdir(parents=True)
    aud8 = audit_corpus(corpus, source_filter="host-8")
    assert aud8["finding_counts"]["abandoned_retirement_dir"] == 1
    ab_finding = next(f for f in aud8["findings"] if f["kind"] == "abandoned_retirement_dir")
    assert ab_finding["path"] == str(abandoned.resolve())
    assert ab_finding["action"] is None
    assert ab_finding["details"]["children"] == ["sess-stranded"]
    assert ab_finding["details"]["is_dir"] is True

    # --- [Fix 10] Same session_id across two sources: repair in host-a must NOT
    #     pollute host-b's audit_stamps in the same normalize_corpus run! ---
    corpus10 = tmp_path / "corpus10"
    stage10 = tmp_path / "_stage10"
    arc_a = corpus10 / "host-a" / "archived"
    s_a = _make_live_session(stage10, "sess-shared", _sample_events("sess-shared"), age_hours=72)
    sessions.archive_session(s_a, arc_a, codec="targz")
    (arc_a / "sess-shared.workspace.yaml").unlink()
    _set_tree_age(arc_a, age_hours=72)

    ss_b = corpus10 / "host-b" / "session-state"
    arc_b = corpus10 / "host-b" / "archived"
    s_b = _make_live_session(ss_b, "sess-shared", _sample_events("sess-shared"), age_hours=72)
    sessions.archive_session(s_b, arc_b, codec="targz")
    _set_tree_age(s_b, age_hours=72)
    _set_tree_age(arc_b, age_hours=72)

    monkeypatch.setattr(
        "agent_logger.corpus_normalize._flush_regular_file", flush_regular_file
    )
    res10 = normalize_corpus(corpus10, apply=True, writers_quiesced=True)
    ops10 = {(op["source_key"], op["action"]): op["outcome"] for op in res10["operations"]}
    assert ops10[("host-b", "retire_identical_live_overlap")] == "applied"
    assert not s_b.exists()
    if platform_supports_acl_preservation():
        assert ops10[("host-a", "extract_missing_sidecars")] == "applied"
        assert (arc_a / "sess-shared.workspace.yaml").is_file()


def test_cli_corpus_normalize_dry_run_apply_and_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    corpus = tmp_path / "corpus"
    stage = tmp_path / "_stage"
    arc = corpus / "host-cli" / "archived"
    s_ok = _make_live_session(stage, "sess-cli-ok", _sample_events("sess-cli-ok"))
    sessions.archive_session(s_ok, arc, codec="targz")
    _set_tree_age(arc / "sess-cli-ok.tar.gz", age_hours=72)
    (arc / "sess-cli-ok.workspace.yaml").unlink()

    assert cli_main(["corpus", "normalize", "--root", str(corpus), "--actions", ""]) == 2
    assert cli_main(["corpus", "normalize", "--root", str(corpus), "--actions", "bogus"]) == 2
    capsys.readouterr()

    rc_dry = cli_main(["corpus", "normalize", "--root", str(corpus)])
    assert rc_dry == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["schema"] == CORPUS_NORMALIZE_SCHEMA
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

    # Corrupt archive exits 1 even on -n dry-run; --dry-run and --apply are mutually exclusive
    (arc / "sess-corrupt.zip").write_bytes(b"not-a-zip")
    rc_n = cli_main(["corpus", "normalize", "--root", str(corpus), "-n"])
    assert rc_n == 1
    n_out = json.loads(capsys.readouterr().out)
    assert n_out["mode"] == "dry-run"
    assert n_out["errors"]
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["corpus", "normalize", "--root", str(corpus), "--dry-run", "--apply"])
    assert exc_info.value.code == 2

    # Sanity: audit schema constant re-export remains valid
    aud = audit_corpus(corpus)
    assert aud["schema"] == CORPUS_AUDIT_SCHEMA
