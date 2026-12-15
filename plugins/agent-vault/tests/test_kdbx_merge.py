"""Unit tests for conflict-safe KeePassXC backup and ``keepassxc-cli merge``."""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from agent_vault import kdbx_merge, kdbx_merge_io, keepassxc, vault_merge_cli


@pytest.fixture(autouse=True)
def _isolate_default_cache_invalidator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent unit tests from clearing the host's real vault cache or contacting a live daemon."""
    monkeypatch.setattr(kdbx_merge, "_default_invalidate_caches", lambda _target: None)


def test_detect_conflict_copies_excludes_ambiguous_hyphenated_siblings(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    target.write_bytes(b"canonical")
    c_num = tmp_path / "vault (1).kdbx"
    c_num.write_bytes(b"num-copy")
    c_copy = tmp_path / "vault - Copy.kdbx"
    c_copy.write_bytes(b"win-copy")
    c_conflict = tmp_path / "vault_conflict_20261215.kdbx"
    c_conflict.write_bytes(b"conflict-copy")
    ambiguous_host = tmp_path / "vault-DESKTOP-01.kdbx"
    ambiguous_host.write_bytes(b"host-copy")
    independent = tmp_path / "vault-work.kdbx"
    independent.write_bytes(b"work-db")
    unrelated = tmp_path / "other.kdbx"
    unrelated.write_bytes(b"unrelated")
    non_kdbx = tmp_path / "vault (2).txt"
    non_kdbx.write_text("ignore", encoding="utf-8")

    found = kdbx_merge.detect_conflict_copies(target)
    assert set(found) == {c_num, c_copy, c_conflict}

    ambiguous = kdbx_merge.detect_ambiguous_siblings(target)
    assert set(ambiguous) == {ambiguous_host, independent}


def test_reconcile_requires_explicit_source_for_ambiguous_siblings(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    independent = tmp_path / "vault-work.kdbx"
    target.write_bytes(b"canonical")
    independent.write_bytes(b"independent-work-vault")

    report = kdbx_merge.reconcile_conflicts(
        "keepassxc-cli",
        target,
        "secret",
        apply=True,
        backup_dir=tmp_path / "backups",
        archive_dir=tmp_path / "archive",
    )
    assert report["state"] == "ambiguous-candidates"
    assert report["conflicts"] == []
    assert report["ambiguous_candidates"] == [str(independent)]
    assert independent.is_file()

    def ok_runner(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        if argv[1] == "merge":
            Path(argv[-2]).write_bytes(b"merged-explicit")
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    explicit = kdbx_merge.reconcile_conflicts(
        "keepassxc-cli",
        target,
        "secret",
        apply=True,
        sources=[independent],
        backup_dir=tmp_path / "backups",
        archive_dir=tmp_path / "archive",
        runner=ok_runner,
    )
    assert explicit["state"] == "merged"
    assert not independent.exists()
    assert target.read_bytes() == b"merged-explicit"


def test_snapshot_backup_fixed_clock_always_retains_new_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "vault.kdbx"
    backups = tmp_path / "backups"
    fixed = datetime(2026, 12, 15, 6, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(kdbx_merge_io, "_utc_now", lambda: fixed)

    # Force descending UUIDs so lexicographic UUID sorting would prune the newest copy.
    counter = iter(range(20, 0, -1))
    monkeypatch.setattr(
        uuid,
        "uuid4",
        lambda: type("U", (), {"hex": f"{next(counter):08x}" + "0" * 24})(),
    )

    last_path: Path | None = None
    for idx in range(4):
        target.write_bytes(f"revision-{idx}".encode("ascii"))
        last_path = kdbx_merge.snapshot_backup(target, backup_dir=backups, keep=2)

    assert last_path is not None
    assert last_path.is_file()
    assert last_path.read_bytes() == b"revision-3"
    remaining = sorted(backups.glob("vault.*.kdbx.bak"))
    assert len(remaining) == 2
    assert last_path in remaining


def test_snapshot_backup_isolates_retention_per_canonical_database(tmp_path: Path) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    db_a = dir_a / "vault.kdbx"
    db_b = dir_b / "vault.kdbx"
    db_team = dir_a / "vault.team.kdbx"
    db_a.write_bytes(b"a-data")
    db_b.write_bytes(b"b-data")
    db_team.write_bytes(b"team-data")
    backups = tmp_path / "backups"

    snap_b = kdbx_merge.snapshot_backup(db_b, backup_dir=backups, keep=1)
    snap_team = kdbx_merge.snapshot_backup(db_team, backup_dir=backups, keep=1)
    for idx in range(3):
        db_a.write_bytes(f"a-{idx}".encode("ascii"))
        kdbx_merge.snapshot_backup(db_a, backup_dir=backups, keep=1)

    assert snap_b.is_file()
    assert snap_team.is_file()
    assert len(list(backups.glob("*.kdbx.bak"))) == 3


def test_snapshot_backup_refuses_non_private_existing_directory(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    target.write_bytes(b"db-bytes")
    shared_dir = tmp_path / "shared-backups"
    shared_dir.mkdir(mode=0o755)
    if os.name != "nt":
        os.chmod(shared_dir, 0o755)  # noqa: S103
    # On Windows, a plain mkdir inherits broad parent ACLs which fail WindowsSecurity.require.
    with pytest.raises(PermissionError):
        kdbx_merge.snapshot_backup(target, backup_dir=shared_dir)


def test_merge_databases_converts_backup_failure_to_structured_result(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    source = tmp_path / "vault (1).kdbx"
    target.write_bytes(b"original")
    source.write_bytes(b"conflict")
    shared_dir = tmp_path / "shared-backups"
    shared_dir.mkdir(mode=0o755)
    if os.name != "nt":
        os.chmod(shared_dir, 0o755)  # noqa: S103

    called = False

    def should_not_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal called
        called = True
        raise AssertionError("keepassxc-cli should not run when backup fails")

    res = kdbx_merge.merge_databases(
        "keepassxc-cli",
        target,
        source,
        "secret",
        backup_dir=shared_dir,
        runner=should_not_run,
    )
    assert res.ok is False
    assert "pre-merge backup failed" in res.detail
    assert called is False
    assert source.read_bytes() == b"conflict"


def test_merge_databases_backs_up_merges_and_verifies(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    source = tmp_path / "vault (1).kdbx"
    target.write_bytes(b"original")
    source.write_bytes(b"peer-changes")
    backups = tmp_path / "backups"
    calls: list[list[str]] = []

    def fake_runner(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert stdin == "secret\n"
        assert timeout == 30.0
        if argv[1] == "merge":
            assert "-s" in argv
            Path(argv[-2]).write_bytes(b"merged-bytes")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[1] == "ls":
            return subprocess.CompletedProcess(argv, 0, stdout="Root/\n", stderr="")
        raise AssertionError(f"unexpected argv: {argv}")

    result = kdbx_merge.merge_databases(
        "keepassxc-cli",
        target,
        source,
        "secret",
        backup_dir=backups,
        runner=fake_runner,
    )
    assert result.ok is True
    assert result.restored_from_backup is False
    assert result.backup_path is not None
    assert Path(result.backup_path).read_bytes() == b"original"
    assert target.read_bytes() == b"merged-bytes"
    assert [c[1] for c in calls] == ["merge", "ls"]


def test_merge_databases_restores_backup_and_preserves_security_on_failure(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    source = tmp_path / "vault (1).kdbx"
    if os.name == "nt":
        raw_src = tmp_path / "seed.kdbx"
        raw_src.write_bytes(b"original-good")
        kdbx_merge_io.ensure_private_dir(tmp_path / "priv")
        target = tmp_path / "priv" / "vault.kdbx"
        source = tmp_path / "priv" / "vault (1).kdbx"
        kdbx_merge_io.write_private_file_from(raw_src, target)
        source.write_bytes(b"peer-changes")
    else:
        target.write_bytes(b"original-good")
        os.chmod(target, 0o600)
        source.write_bytes(b"peer-changes")
    backups = tmp_path / "backups"

    def corrupting_runner(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        if argv[1] == "merge":
            Path(argv[-2]).write_bytes(b"corrupted")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        if argv[1] == "ls":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="corrupt header")
        raise AssertionError(argv)

    result = kdbx_merge.merge_databases(
        "keepassxc-cli",
        target,
        source,
        "secret",
        backup_dir=backups,
        runner=corrupting_runner,
    )
    assert result.ok is False
    # Live target was never mutated because merge+verify ran on an isolated working copy.
    assert result.restored_from_backup is False
    assert target.read_bytes() == b"original-good"
    assert source.read_bytes() == b"peer-changes"
    if os.name == "nt":
        win = kdbx_merge_io._windows_security()
        assert win is not None
        win.require(target, directory=False)
    else:
        assert stat.S_IMODE(target.lstat().st_mode) == 0o600


def test_merge_databases_serializes_overlapping_success_and_failure(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    src_ok = tmp_path / "vault (1).kdbx"
    src_fail = tmp_path / "vault (2).kdbx"
    target.write_bytes(b"v0-initial")
    src_ok.write_bytes(b"good-change")
    src_fail.write_bytes(b"bad-change")
    backups = tmp_path / "backups"

    entered_first = threading.Event()
    release_first = threading.Event()
    outcomes: dict[str, kdbx_merge.MergeResult] = {}

    def runner_ok(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        if argv[1] == "merge":
            entered_first.set()
            assert release_first.wait(timeout=5.0)
            Path(argv[-2]).write_bytes(b"v1-merged-success")
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    def runner_fail(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        if argv[1] == "merge":
            Path(argv[-2]).write_bytes(b"corrupted-by-second")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="merge boom")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    t1 = threading.Thread(
        target=lambda: outcomes.__setitem__(
            "ok",
            kdbx_merge.merge_databases(
                "keepassxc-cli", target, src_ok, "secret", backup_dir=backups, runner=runner_ok,
            ),
        )
    )
    t2 = threading.Thread(
        target=lambda: outcomes.__setitem__(
            "fail",
            kdbx_merge.merge_databases(
                "keepassxc-cli",
                target,
                src_fail,
                "secret",
                backup_dir=backups,
                runner=runner_fail,
            ),
        )
    )

    t1.start()
    assert entered_first.wait(timeout=5.0)
    t2.start()
    # Give t2 time to hit the writer lease before releasing t1.
    threading.Event().wait(0.15)
    release_first.set()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert outcomes["ok"].ok is True
    assert outcomes["fail"].ok is False
    # Second call serialized after first and restored v1, NOT stale v0.
    assert target.read_bytes() == b"v1-merged-success"


def test_reconcile_missing_target_fails_instead_of_reporting_clean(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.kdbx"
    report = kdbx_merge.reconcile_conflicts("keepassxc-cli", missing, "secret", apply=False)
    assert report["state"] == "failed"
    assert "missing" in report["detail"].lower()


def test_reconcile_preserves_conflict_when_source_mutates_before_archival(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    conflict = tmp_path / "vault (1).kdbx"
    target.write_bytes(b"base")
    conflict.write_bytes(b"rev1-merged")
    backups = tmp_path / "backups"
    archive = tmp_path / "archive"

    def mutating_sync_runner(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        if argv[1] == "merge":
            # Verify merge reads the immutable staged snapshot, not the live synced sibling.
            assert Path(argv[-1]) != conflict
            assert Path(argv[-1]).read_bytes() == b"rev1-merged"
            Path(argv[-2]).write_bytes(b"merged-rev1")
            # Simulate sync client writing a newer revision to the live conflict file mid-merge.
            conflict.write_bytes(b"rev2-newer-unmerged")
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    report = kdbx_merge.reconcile_conflicts(
        "keepassxc-cli",
        target,
        "secret",
        apply=True,
        backup_dir=backups,
        archive_dir=archive,
        runner=mutating_sync_runner,
    )
    assert report["state"] == "degraded"
    assert report["results"][0]["ok"] is True
    assert report["results"][0]["archived"] is False
    assert report["results"][0]["conflict_changed"] is True
    # Newer unmerged revision stays intact in the synced directory!
    assert conflict.is_file()
    assert conflict.read_bytes() == b"rev2-newer-unmerged"


def test_reconcile_archive_failure_preserves_merge_and_continues_remaining(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    c1 = tmp_path / "vault (1).kdbx"
    c2 = tmp_path / "vault (2).kdbx"
    target.write_bytes(b"base")
    c1.write_bytes(b"first")
    c2.write_bytes(b"second")
    backups = tmp_path / "backups"
    # Pre-create a non-private archive dir so archival fails with PermissionError.
    bad_archive = tmp_path / "shared-archive"
    bad_archive.mkdir(mode=0o755)
    if os.name != "nt":
        os.chmod(bad_archive, 0o755)  # noqa: S103

    merged_sources: list[bytes] = []

    def ok_runner(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        if argv[1] == "merge":
            merged_sources.append(Path(argv[-1]).read_bytes())
            Path(argv[-2]).write_bytes(b"merged")
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    report = kdbx_merge.reconcile_conflicts(
        "keepassxc-cli",
        target,
        "secret",
        apply=True,
        backup_dir=backups,
        archive_dir=bad_archive,
        runner=ok_runner,
    )
    assert report["state"] == "degraded"
    assert len(report["results"]) == 2
    assert all(r["ok"] is True for r in report["results"])
    assert all(r["archived"] is False and r.get("archive_error") for r in report["results"])
    assert set(merged_sources) == {b"first", b"second"}


def test_reconcile_conflicts_dry_run_then_apply_archives_merged_copies(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    conflict = tmp_path / "vault (1).kdbx"
    target.write_bytes(b"base")
    conflict.write_bytes(b"extra")
    backups = tmp_path / "backups"
    archive = tmp_path / "archive"

    dry = kdbx_merge.reconcile_conflicts("keepassxc-cli", target, None, apply=False)
    assert dry["state"] == "conflicts-detected"
    assert dry["conflicts"] == [str(conflict)]
    assert conflict.is_file()

    locked = kdbx_merge.reconcile_conflicts("keepassxc-cli", target, None, apply=True)
    assert locked["state"] == "locked"
    assert conflict.is_file()

    def ok_runner(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        if argv[1] == "merge":
            Path(argv[-2]).write_bytes(b"merged")
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    applied = kdbx_merge.reconcile_conflicts(
        "keepassxc-cli",
        target,
        "secret",
        apply=True,
        backup_dir=backups,
        archive_dir=archive,
        runner=ok_runner,
    )
    assert applied["state"] == "merged"
    assert not conflict.exists()
    archived_path = Path(applied["results"][0]["archived_to"])
    assert archived_path.is_file()
    assert archived_path.read_bytes() == b"extra"

    clean = kdbx_merge.reconcile_conflicts("keepassxc-cli", target, None, apply=False)
    assert clean["state"] == "clean"


def test_cli_suppresses_tty_prompt_in_agent_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "vault.kdbx"
    conflict = tmp_path / "vault (1).kdbx"
    target.write_bytes(b"base")
    conflict.write_bytes(b"extra")

    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "agent-session-123")
    monkeypatch.setattr(
        keepassxc.KeePassXCBackend, "_find_cli", staticmethod(lambda: "keepassxc-cli"),
    )
    from agent_vault import terminal_input

    monkeypatch.setattr(terminal_input, "_has_controlling_tty", lambda: True)

    def fail_if_prompted(_prompt: str) -> str:
        raise AssertionError("must not prompt on TTY during agent session")

    monkeypatch.setattr(terminal_input, "_read_password_from_tty", fail_if_prompted)

    args = argparse.Namespace(
        kpdb=str(target),
        sources=None,
        apply=True,
        password_stdin=False,
        backup_dir=str(tmp_path / "backups"),
        archive_dir=str(tmp_path / "archive"),
        json=True,
    )
    rc = vault_merge_cli.cmd_vault_merge_conflicts(args)
    assert rc == 2
    assert '"state": "locked"' in capsys.readouterr().out


def test_cli_human_output_includes_failure_and_recovery_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "vault.kdbx"
    conflict = tmp_path / "vault (1).kdbx"
    target.write_bytes(b"base")
    conflict.write_bytes(b"extra")

    monkeypatch.setattr(
        keepassxc.KeePassXCBackend, "_find_cli", staticmethod(lambda: "keepassxc-cli"),
    )
    monkeypatch.setattr(
        kdbx_merge,
        "reconcile_conflicts",
        lambda *_a, **_kw: {
            "schema": kdbx_merge.SCHEMA,
            "version": 1,
            "state": "degraded",
            "apply": True,
            "target": str(target),
            "conflicts": [str(conflict)],
            "ambiguous_candidates": [],
            "results": [
                {
                    "ok": False,
                    "target": str(target),
                    "source": str(conflict),
                    "backup_path": str(tmp_path / "backups" / "vault.bak"),
                    "restored_from_backup": False,
                    "detail": "post-merge verification failed; backup restore failed: disk full",
                }
            ],
        },
    )

    args = argparse.Namespace(
        kpdb=str(target),
        sources=None,
        apply=True,
        password_stdin=False,
        backup_dir=None,
        archive_dir=None,
        json=False,
    )
    monkeypatch.setenv("COPILOT_AGENT_SESSION_ID", "agent-session-123")
    rc = vault_merge_cli.cmd_vault_merge_conflicts(args)
    out = capsys.readouterr().out
    assert rc == 1
    assert "degraded" in out
    assert "post-merge verification failed" in out
    assert "vault.bak" in out
    assert "manual recovery" in out


def test_ordinary_backend_mutation_serializes_with_merge_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "vault.kdbx"
    source = tmp_path / "vault (1).kdbx"
    target.write_bytes(b"v0-initial")
    source.write_bytes(b"bad-conflict")
    backups = tmp_path / "backups"

    entered_edit = threading.Event()
    release_edit = threading.Event()

    backend = keepassxc.KeePassXCBackend()
    backend._cli_path = "keepassxc-cli"
    backend.set_password(str(target), "secret")

    def fake_subproc(argv: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        entered_edit.set()
        assert release_edit.wait(timeout=5.0)
        target.write_bytes(b"v1-ordinary-edit")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_subproc)

    edit_out: list[tuple[bool, str]] = []
    merge_out: list[kdbx_merge.MergeResult] = []

    def failing_merge(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        _ = stdin, timeout
        if argv[1] == "merge":
            Path(argv[-2]).write_bytes(b"corrupted-by-merge")
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="merge boom")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    t_edit = threading.Thread(
        target=lambda: edit_out.append(backend.edit_password(str(target), "/entry", "new-pw")),
    )
    t_merge = threading.Thread(
        target=lambda: merge_out.append(
            kdbx_merge.merge_databases(
                "keepassxc-cli",
                target,
                source,
                "secret",
                backup_dir=backups,
                runner=failing_merge,
                cache_invalidator=lambda _p: None,
            )
        ),
    )

    t_edit.start()
    assert entered_edit.wait(timeout=5.0)
    t_merge.start()
    threading.Event().wait(0.15)
    release_edit.set()
    t_edit.join(timeout=10.0)
    t_merge.join(timeout=10.0)

    assert edit_out == [(True, "Password updated")]
    assert merge_out[0].ok is False
    # Failing merge serialized after edit_password and restored v1, NOT stale v0.
    assert target.read_bytes() == b"v1-ordinary-edit"


def test_reconcile_stops_remaining_conflicts_when_rollback_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "vault.kdbx"
    c1 = tmp_path / "vault (1).kdbx"
    c2 = tmp_path / "vault (2).kdbx"
    target.write_bytes(b"base")
    c1.write_bytes(b"first")
    c2.write_bytes(b"second")
    backups = tmp_path / "backups"
    archive = tmp_path / "archive"

    def fail_restore(src: Path, dst: Path, _sec: Any) -> None:
        _ = src
        dst.write_bytes(b"partial-publish")
        raise OSError("disk full during publish")

    monkeypatch.setattr(kdbx_merge, "restore_file_preserving_security", fail_restore)

    merge_calls = 0

    def ok_merge_runner(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        nonlocal merge_calls
        _ = stdin, timeout
        if argv[1] == "merge":
            merge_calls += 1
            Path(argv[-2]).write_bytes(b"merged-work")
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    report = kdbx_merge.reconcile_conflicts(
        "keepassxc-cli",
        target,
        "secret",
        apply=True,
        backup_dir=backups,
        archive_dir=archive,
        runner=ok_merge_runner,
    )
    assert report["state"] == "degraded"
    assert merge_calls == 1
    assert len(report["results"]) == 1
    assert report["results"][0]["aborted_remaining"] is True
    assert "rollback failure" in report["detail"]
    assert c2.read_bytes() == b"second"


def test_merge_preserves_external_live_target_update(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    source = tmp_path / "vault (1).kdbx"
    target.write_bytes(b"v0-base")
    source.write_bytes(b"conflict-delta")
    backups = tmp_path / "backups"

    def racing_external_writer(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        _ = stdin, timeout
        if argv[1] == "merge":
            Path(argv[-2]).write_bytes(b"merged-stale")
            # External sync client or KeePassXC GUI updates the live target mid-merge.
            target.write_bytes(b"v2-external-sync-update")
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    res = kdbx_merge.merge_databases(
        "keepassxc-cli",
        target,
        source,
        "secret",
        backup_dir=backups,
        runner=racing_external_writer,
    )
    assert res.ok is False
    assert "changed externally" in res.detail
    assert target.read_bytes() == b"v2-external-sync-update"


def test_archive_preserves_unmerged_claim_when_live_file_recreated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    live = tmp_path / "vault (1).kdbx"
    live.write_bytes(b"rev1-merged")
    staging = tmp_path / "staging"
    archive = tmp_path / "archive"
    staged = kdbx_merge_io.stage_immutable_copy(live, staging)

    real_replace = os.replace
    recreated = False

    def racing_replace(src: Any, dst: Any) -> None:
        nonlocal recreated
        real_replace(src, dst)
        if not recreated and Path(src) == live:
            recreated = True
            # Mutate claimed file to simulate newer revision, AND recreate live path.
            Path(dst).write_bytes(b"rev2-claimed-unmerged")
            live.write_bytes(b"rev3-recreated-live")

    monkeypatch.setattr(os, "replace", racing_replace)

    recovery_path, changed, detail = kdbx_merge_io.archive_verified_conflict(
        live, staged, archive,
    )
    assert changed is True
    assert recovery_path is not None
    assert recovery_path.is_file()
    assert recovery_path.read_bytes() == b"rev2-claimed-unmerged"
    assert live.read_bytes() == b"rev3-recreated-live"
    assert str(recovery_path) in detail


def test_merge_databases_invokes_cache_invalidator_only_on_verified_success(
    tmp_path: Path,
) -> None:
    target = tmp_path / "vault.kdbx"
    source = tmp_path / "vault (1).kdbx"
    target.write_bytes(b"base")
    source.write_bytes(b"delta")
    backups = tmp_path / "backups"
    invalidated: list[Path] = []

    def ok_runner(
        argv: list[str], *, stdin: str, timeout: float,
    ) -> subprocess.CompletedProcess[str]:
        _ = stdin, timeout
        if argv[1] == "merge":
            Path(argv[-2]).write_bytes(b"merged")
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    res = kdbx_merge.merge_databases(
        "keepassxc-cli",
        target,
        source,
        "secret",
        backup_dir=backups,
        runner=ok_runner,
        cache_invalidator=invalidated.append,
    )
    assert res.ok is True
    assert invalidated == [target]


def test_cli_backup_dry_run_previews_pruning_without_mutating_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    target = tmp_path / "vault.kdbx"
    target.write_bytes(b"db-bytes")
    backups = tmp_path / "backups"
    snap1 = kdbx_merge.snapshot_backup(target, backup_dir=backups, keep=5)
    snap2 = kdbx_merge.snapshot_backup(target, backup_dir=backups, keep=5)

    args = argparse.Namespace(
        kpdb=str(target),
        backup_dir=str(backups),
        keep=1,
        dry_run=True,
        json=True,
    )
    rc = vault_merge_cli.cmd_vault_backup(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert set(payload["would_prune"]) == {str(snap1), str(snap2)}
    # Nothing created or deleted on dry-run.
    assert snap1.is_file()
    assert snap2.is_file()
    assert len(list(backups.glob("*.kdbx.bak"))) == 2
