"""Regression tests for corpus normalization performance, batching, and permissions."""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest

from agent_logger import sessions
from agent_logger.corpus_audit_fs import ArchivedStoreIndex, read_present_sidecars_bounded
from agent_logger.corpus_normalize import normalize_corpus
from agent_logger.corpus_platform import platform_supports_acl_preservation
from agent_logger.session_codecs import ArchiveMemberDigest, Codec, TarGzCodec


def _sample_events(session_id: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "session.start",
            "timestamp": "2026-12-15T10:00:00Z",
            "data": {"sessionId": session_id, "startTime": "2026-12-15T10:00:00Z"},
        },
        {
            "type": "user.message",
            "timestamp": "2026-12-15T10:00:01Z",
            "data": {"content": "hello"},
        },
    ]


def _set_age(path: Path, *, age_hours: float = 72.0) -> None:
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
    *,
    origin: dict[str, Any] | None = None,
    extra_files: dict[str, str] | None = None,
) -> Path:
    sdir = state_root / session_id
    sdir.mkdir(parents=True, exist_ok=True)
    with (sdir / "events.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for ev in _sample_events(session_id):
            fh.write(json.dumps(ev) + "\n")
    (sdir / "workspace.yaml").write_text(f"id: {session_id}\n", encoding="utf-8")
    if origin is not None:
        (sdir / "origin.json").write_text(json.dumps(origin), encoding="utf-8")
    for rel, text in (extra_files or {}).items():
        p = sdir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    _set_age(sdir)
    return sdir


def test_archived_store_index_avoids_quadratic_scans_and_invalidates_on_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-perf"
    ss = host / "session-state"
    arc = host / "archived"
    stage = tmp_path / "_stage"

    # Populate 6 actionable live overlaps + 6 actionable missing-sidecar sessions.
    for i in range(6):
        sid = f"sess-overlap-{i}"
        sdir = _make_live_session(ss, sid)
        sessions.archive_session(sdir, arc, codec="targz")
        _set_age(sdir)
    for i in range(6):
        sid = f"sess-sc-{i}"
        sdir = _make_live_session(stage, sid)
        sessions.archive_session(sdir, arc, codec="targz")
        (arc / f"{sid}.workspace.yaml").unlink()
    _set_age(arc)

    archived_scans_after_audit = 0
    in_apply_phase = False
    real_arc = arc.resolve()
    orig_scandir = os.scandir

    def _counting_scandir(path: Any = ".") -> Any:
        nonlocal archived_scans_after_audit
        if in_apply_phase and Path(path).resolve() == real_arc:
            archived_scans_after_audit += 1
        return orig_scandir(path)

    def _mark_apply(_audit: dict[str, Any]) -> None:
        nonlocal in_apply_phase
        in_apply_phase = True

    monkeypatch.setattr(os, "scandir", _counting_scandir)
    res = normalize_corpus(
        corpus,
        apply=True,
        writers_quiesced=True,
        on_after_audit=_mark_apply,
    )
    if platform_supports_acl_preservation():
        assert res["outcome_counts"] == {"applied": 12}
    else:
        assert res["outcome_counts"] == {
            "applied": 6,
            "skipped_permissions_not_preservable": 6,
        }
    # Strictly O(1) directory scans across all 12 actionable sessions (1 probe
    # for case-sensitivity + 1 initial index build, never O(N) per-session scans).
    assert archived_scans_after_audit <= 2

    # Verify external directory mutation invalidates the cached index cleanly.
    idx = ArchivedStoreIndex(real_arc)
    assert idx.archives_for("sess-sc-0") == [real_arc / "sess-sc-0.tar.gz"]
    ext_dir = tmp_path / "_ext"
    s_new = _make_live_session(ext_dir, "sess-ext")
    sessions.archive_session(s_new, real_arc, codec="targz")
    assert idx.archives_for("sess-ext") == [real_arc / "sess-ext.tar.gz"]
    assert "workspace.yaml" in idx.sidecars_for("sess-ext")


def test_sidecar_extraction_batches_present_members_in_one_tar_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = tmp_path / "corpus"
    arc = corpus / "host-tar" / "archived"
    stage = tmp_path / "_stage"

    # Session 1: only workspace.yaml present (no origin.json or review-annotations.json)
    s1 = _make_live_session(stage, "sess-one-sc")
    sessions.archive_session(s1, arc, codec="targz")
    (arc / "sess-one-sc.workspace.yaml").unlink()

    # Session 2: workspace.yaml + origin.json present (no review-annotations.json)
    s2 = _make_live_session(stage, "sess-two-sc", origin={"machine": "host-tar"})
    sessions.archive_session(s2, arc, codec="targz")
    (arc / "sess-two-sc.workspace.yaml").unlink()
    (arc / "sess-two-sc.origin.json").unlink()
    _set_age(arc)

    targz_codec = sessions.get_codec("targz")
    assert isinstance(targz_codec, TarGzCodec)
    scan_counts: dict[str, int] = {}
    in_apply = False
    orig_scan = targz_codec._scan_members

    def _counting_scan(archive: Path, *args: Any, **kwargs: Any) -> Any:
        if in_apply:
            scan_counts[archive.name] = scan_counts.get(archive.name, 0) + 1
        return orig_scan(archive, *args, **kwargs)

    def _start_apply(_audit: dict[str, Any]) -> None:
        nonlocal in_apply
        in_apply = True

    monkeypatch.setattr(targz_codec, "_scan_members", _counting_scan)
    res = normalize_corpus(
        corpus,
        apply=True,
        actions=["extract_missing_sidecars"],
        writers_quiesced=True,
        on_after_audit=_start_apply,
    )
    if platform_supports_acl_preservation():
        assert res["outcome_counts"] == {"applied": 2}
        assert (arc / "sess-one-sc.workspace.yaml").is_file()
        assert (arc / "sess-two-sc.workspace.yaml").is_file()
        assert (arc / "sess-two-sc.origin.json").is_file()
        # Each archive is scanned once for member_digests verification and ONCE
        # for batched sidecar staging (2 total, never 1 + 3 = 4!).
        assert scan_counts["sess-one-sc.tar.gz"] == 2
        assert scan_counts["sess-two-sc.tar.gz"] == 2

    # Custom single-member-only codec (no stage_members_bounded override) falls back cleanly.
    class _SingleMemberCodec(Codec):
        name = "single-only"
        suffix = ".single"

        def __init__(self) -> None:
            self.calls: list[tuple[str, int]] = []

        def archive_dir(self, source_dir: Path, dest_path: Path) -> None:
            raise NotImplementedError

        def list_members(self, archive: Path) -> list[str]:
            return ["workspace.yaml", "origin.json"]

        def member_digests(self, archive: Path) -> dict[str, ArchiveMemberDigest]:
            return {}

        def read_member(self, archive: Path, member: str) -> bytes | None:
            return b"ok"

        def read_member_bounded(
            self, archive: Path, member: str, *, max_bytes: int
        ) -> bytes | None:
            self.calls.append((member, max_bytes))
            return f"data:{member}".encode()

        def extract_all(self, archive: Path, dest_dir: Path) -> None:
            raise NotImplementedError

    custom = _SingleMemberCodec()
    out = read_present_sidecars_bounded(
        custom,
        tmp_path / "dummy.single",
        {"workspace.yaml", "origin.json"},
        {"workspace.yaml": 1024, "origin.json": 2048},
    )
    assert out == {"origin.json": b"data:origin.json", "workspace.yaml": b"data:workspace.yaml"}
    assert custom.calls == [("origin.json", 2048), ("workspace.yaml", 1024)]


def test_retire_live_overlap_removes_readonly_0555_session_directories(
    tmp_path: Path,
) -> None:
    corpus = tmp_path / "corpus"
    host = corpus / "host-ro"
    ss = host / "session-state"
    arc = host / "archived"

    s_ro = _make_live_session(
        ss,
        "sess-ro-dir",
        extra_files={"files/sub/note.txt": "readonly-tree-payload\n"},
    )
    sessions.archive_session(s_ro, arc, codec="targz")
    _set_age(s_ro)
    _set_age(arc)

    # Mark files 0400 and nested + root session directories 0500 (POSIX blocks
    # child unlink unless parent directory write permission is restored first).
    sub_dir = s_ro / "files" / "sub"
    files_dir = s_ro / "files"
    for fpath in (s_ro / "events.jsonl", s_ro / "workspace.yaml", sub_dir / "note.txt"):
        os.chmod(fpath, stat.S_IRUSR)
    for dpath in (sub_dir, files_dir, s_ro):
        os.chmod(dpath, stat.S_IRUSR | stat.S_IXUSR)

    try:
        res = normalize_corpus(
            corpus,
            apply=True,
            actions=["retire_identical_live_overlap"],
            writers_quiesced=True,
        )
        assert res["outcome_counts"] == {"applied": 1}
        assert not s_ro.exists()
        assert not list(host.glob(".corpus-retire-*"))
    finally:
        # Ensure pytest cleanup succeeds even if an assertion failed mid-test.
        for dpath in (s_ro, files_dir, sub_dir):
            if dpath.exists():
                os.chmod(dpath, stat.S_IRWXU)
