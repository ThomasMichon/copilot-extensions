"""Regression tests for corpus normalization performance, batching, and permissions."""

from __future__ import annotations

import ctypes
import json
import os
import stat
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest

from agent_logger import sessions
from agent_logger.corpus_audit_fs import ArchivedStoreIndex, read_present_sidecars_bounded
from agent_logger.corpus_normalize import (
    CORPUS_JOURNAL_SCHEMA,
    _verify_existing_journal_content,
    normalize_corpus,
)
from agent_logger.corpus_platform import (
    copy_windows_owner_and_dacl,
    platform_supports_acl_preservation,
)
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

    # Populate 6 live overlaps + 6 missing-sidecar sessions + 4 wrapped archives.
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
    for i in range(4):
        sid = f"sess-wrap-{i}"
        ev_bytes = "\n".join(json.dumps(e) for e in _sample_events(sid)).encode() + b"\n"
        with zipfile.ZipFile(arc / f"{sid}.zip", "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"{sid}/events.jsonl", ev_bytes)
            zf.writestr(f"{sid}/workspace.yaml", f"id: {sid}\n".encode())
    _set_age(arc)

    archived_scans_after_audit = 0
    in_apply_phase = False
    real_arc = arc.resolve()
    orig_scandir = os.scandir

    def _counting_scandir(path: Any = ".") -> Any:
        nonlocal archived_scans_after_audit
        if (
            in_apply_phase
            and isinstance(path, (str, os.PathLike))
            and Path(path).resolve() == real_arc
        ):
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
        assert res["outcome_counts"] == {"applied": 16}
    else:
        assert res["outcome_counts"] == {
            "applied": 6,
            "skipped_permissions_not_preservable": 10,
        }
    # Strictly O(1) directory scans across all 16 actionable sessions (6 live
    # retirements + 6 sidecar extractions + 4 wrapped repacks).
    assert archived_scans_after_audit <= 2

    # Refused sidecar publications (permissions_not_preservable after temp-file
    # creation/unlink) must also keep the store index fresh across N sessions.
    if platform_supports_acl_preservation():
        for i in range(4):
            (arc / f"sess-sc-{i}.workspace.yaml").unlink()
        _set_age(arc)
        monkeypatch.setattr(
            "agent_logger.corpus_platform.copy_windows_owner_and_dacl",
            lambda _s, _d: False,
        )
        monkeypatch.setattr(
            "agent_logger.corpus_platform.preserve_posix_access",
            lambda _s, _d: False,
        )
        archived_scans_after_audit = 0
        in_apply_phase = False
        refused = normalize_corpus(
            corpus,
            apply=True,
            actions=["extract_missing_sidecars"],
            writers_quiesced=True,
            on_after_audit=_mark_apply,
        )
        assert refused["outcome_counts"] == {"skipped_permissions_not_preservable": 8}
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


def test_existing_journal_validation_streams_without_read_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = tmp_path / ".corpus-normalize-journal.jsonl"
    row = json.dumps({"schema": CORPUS_JOURNAL_SCHEMA, "phase": "intent", "action": "test"})
    journal.write_text((row + "\n") * 50, encoding="utf-8")

    def _forbid_read_bytes(self: Path) -> bytes:
        raise AssertionError("journal validation must stream instead of calling read_bytes")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)
    _verify_existing_journal_content(journal)

    # Missing trailing newline and invalid UTF-8 are still caught incrementally.
    no_nl = tmp_path / "no-nl.jsonl"
    no_nl.write_text(row + "\n" + row, encoding="utf-8")
    with pytest.raises(ValueError, match="trailing newline"):
        _verify_existing_journal_content(no_nl)

    bad_utf8 = tmp_path / "bad-utf8.jsonl"
    bad_utf8.write_bytes(b"\xff\xfe\n")
    with pytest.raises(ValueError, match="UTF-8"):
        _verify_existing_journal_content(bad_utf8)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DACL inheritance regression")
def test_windows_dacl_copy_does_not_inherit_broader_parent_grants(tmp_path: Path) -> None:
    if sys.platform != "win32":
        return
    from ctypes import wintypes

    from agent_logger.sync.provenance import windows_extended_path

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)
    ]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.ULONG),
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p

    def _owner_sid_str(p: Path) -> str:
        owner, desc = ctypes.c_void_p(), ctypes.c_void_p()
        err = advapi.GetNamedSecurityInfoW(
            windows_extended_path(p), 1, 0x01,
            ctypes.byref(owner), None, None, None, ctypes.byref(desc),
        )
        assert err == 0
        try:
            sid_ptr = wintypes.LPWSTR()
            assert advapi.ConvertSidToStringSidW(owner, ctypes.byref(sid_ptr))
            try:
                assert sid_ptr.value is not None
                return sid_ptr.value
            finally:
                kernel.LocalFree(sid_ptr)
        finally:
            kernel.LocalFree(desc)

    def _apply_sddl_dacl(p: Path, sddl: str, *, protected: bool) -> None:
        sd = ctypes.c_void_p()
        assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(sd), None
        )
        try:
            present, defaulted = wintypes.BOOL(), wintypes.BOOL()
            dacl = ctypes.c_void_p()
            assert advapi.GetSecurityDescriptorDacl(
                sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
            )
            sec_info = 0x00000004 | (0x80000000 if protected else 0x20000000)
            assert (
                advapi.SetNamedSecurityInfoW(
                    windows_extended_path(p), 1, sec_info, None, None, dacl, None
                )
                == 0
            )
        finally:
            kernel.LocalFree(sd)

    def _dacl_sddl(p: Path) -> str:
        dacl, desc = ctypes.c_void_p(), ctypes.c_void_p()
        err = advapi.GetNamedSecurityInfoW(
            windows_extended_path(p), 1, 0x04,
            None, None, ctypes.byref(dacl), None, ctypes.byref(desc),
        )
        assert err == 0
        try:
            out = wintypes.LPWSTR()
            assert advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                desc, 1, 0x04, ctypes.byref(out), None
            )
            try:
                assert out.value is not None
                return out.value
            finally:
                kernel.LocalFree(out)
        finally:
            kernel.LocalFree(desc)

    restrictive_dir = tmp_path / "private_src"
    permissive_dir = tmp_path / "shared_corpus"
    restrictive_dir.mkdir()
    permissive_dir.mkdir()
    owner_sid = _owner_sid_str(restrictive_dir)

    # Restrictive parent grants ONLY owner; permissive parent also grants Everyone (WD) read.
    _apply_sddl_dacl(restrictive_dir, f"D:P(A;OICI;FA;;;{owner_sid})", protected=True)
    _apply_sddl_dacl(
        permissive_dir, f"D:P(A;OICI;FA;;;{owner_sid})(A;OICI;FR;;;WD)", protected=True
    )

    # Create file inside restrictive_dir (inherits restrictive DACL, stays unprotected),
    # then move it into permissive_dir (NTFS move preserves the unprotected restrictive DACL).
    src_file = restrictive_dir / "moved.tar.gz"
    src_file.write_bytes(b"archive-bytes")
    moved_src = permissive_dir / "moved.tar.gz"
    os.rename(src_file, moved_src)
    assert ";WD)" not in _dacl_sddl(moved_src)

    # Replacement/sidecar created in permissive_dir starts with Everyone read inherited;
    # copying moved_src's DACL MUST NOT retain or re-inherit Everyone (WD) read!
    dest_file = permissive_dir / "moved.workspace.yaml"
    dest_file.write_bytes(b"id: moved\n")
    assert copy_windows_owner_and_dacl(moved_src, dest_file) is True
    dest_sddl = _dacl_sddl(dest_file)
    assert ";WD)" not in dest_sddl
    assert "S-1-1-0" not in dest_sddl
