"""Unit tests for conflict-safe KeePassXC backup and ``keepassxc-cli merge``."""

from __future__ import annotations

import subprocess
from pathlib import Path

from agent_vault import kdbx_merge


def test_detect_conflict_copies_finds_cloud_sync_duplicates_only(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    target.write_bytes(b"canonical")
    c_host = tmp_path / "vault-DESKTOP-01.kdbx"
    c_host.write_bytes(b"host-copy")
    c_num = tmp_path / "vault (1).kdbx"
    c_num.write_bytes(b"num-copy")
    c_conflict = tmp_path / "vault_conflict_20261215.kdbx"
    c_conflict.write_bytes(b"conflict-copy")
    unrelated = tmp_path / "other.kdbx"
    unrelated.write_bytes(b"unrelated")
    non_kdbx = tmp_path / "vault-DESKTOP-01.txt"
    non_kdbx.write_text("ignore", encoding="utf-8")

    found = kdbx_merge.detect_conflict_copies(target)
    assert set(found) == {c_host, c_num, c_conflict}


def test_snapshot_backup_creates_copy_and_prunes_oldest(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    target.write_bytes(b"db-bytes")
    backups = tmp_path / "backups"

    created: list[Path] = []
    for _ in range(4):
        created.append(kdbx_merge.snapshot_backup(target, backup_dir=backups, keep=2))

    remaining = sorted(backups.glob("vault.*.kdbx.bak"))
    assert len(remaining) == 2
    assert remaining[-1].read_bytes() == b"db-bytes"


def test_merge_databases_backs_up_merges_and_verifies(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    source = tmp_path / "vault-HOST2.kdbx"
    target.write_bytes(b"original")
    source.write_bytes(b"peer-changes")
    backups = tmp_path / "backups"
    calls: list[list[str]] = []

    def fake_runner(argv: list[str], *, stdin: str, timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert stdin == "secret\n"
        assert timeout == 30.0
        if argv[1] == "merge":
            assert "-s" in argv
            target.write_bytes(b"merged-bytes")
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


def test_merge_databases_restores_backup_on_verification_failure(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    source = tmp_path / "vault-HOST2.kdbx"
    target.write_bytes(b"original-good")
    source.write_bytes(b"peer-changes")
    backups = tmp_path / "backups"

    def corrupting_runner(argv: list[str], *, stdin: str, timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[1] == "merge":
            target.write_bytes(b"corrupted")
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
    assert result.restored_from_backup is True
    assert target.read_bytes() == b"original-good"
    assert source.read_bytes() == b"peer-changes"


def test_reconcile_conflicts_dry_run_then_apply_archives_merged_copies(tmp_path: Path) -> None:
    target = tmp_path / "vault.kdbx"
    conflict = tmp_path / "vault-LAPTOP.kdbx"
    target.write_bytes(b"base")
    conflict.write_bytes(b"extra")
    backups = tmp_path / "backups"
    archive = tmp_path / "archive"

    # Dry-run leaves conflict copy in place.
    dry = kdbx_merge.reconcile_conflicts("keepassxc-cli", target, None, apply=False)
    assert dry["state"] == "conflicts-detected"
    assert dry["conflicts"] == [str(conflict)]
    assert conflict.is_file()

    # Locked vault refuses apply without touching files.
    locked = kdbx_merge.reconcile_conflicts("keepassxc-cli", target, None, apply=True)
    assert locked["state"] == "locked"
    assert conflict.is_file()

    # Apply merges and archives the conflict copy.
    def ok_runner(argv: list[str], *, stdin: str, timeout: float) -> subprocess.CompletedProcess[str]:
        if argv[1] == "merge":
            target.write_bytes(b"merged")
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

    # Subsequent dry-run is clean.
    clean = kdbx_merge.reconcile_conflicts("keepassxc-cli", target, None, apply=False)
    assert clean["state"] == "clean"
