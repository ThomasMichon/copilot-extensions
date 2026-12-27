"""Use disposable profiles; never exercise repair against an installed footprint."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import IO, Any, cast

import pytest
from _footprint_migration_fixtures import isolate_home

from worktree_manager import footprint_fence_owner as owners
from worktree_manager import footprint_fence_repair as repair
from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_detach as detached


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    return isolate_home(tmp_path, monkeypatch)


@pytest.fixture
def fence(home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(follow, "fence_process_scope", lambda: "fixture-scope")
    monkeypatch.setattr(follow, "_start_ticks", lambda _pid: 123)
    follow.raise_fence(home, "fixture-owner", 60)
    path = follow.folder(home) / "fence"
    assert owners.read(path) is not None, "test filesystem must support fence witnesses"
    return path


@pytest.mark.parametrize("unreadable", [False, True])
def test_repair_quarantines_proven_generation_and_unblocks_admission(
    home: Path, fence: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    unreadable: bool,
) -> None:
    assert follow.renew_fence(home, "fixture-owner", 120)
    old = b"damaged fence\n"
    fence.write_bytes(old)
    monkeypatch.setattr(owners, "process_state", lambda *_: "exited")
    if unreadable:
        original_open = Path.open

        def fail_fence_reads(path: Path, *args: Any, **kwargs: Any) -> IO[Any]:
            if path == fence:
                raise PermissionError("fixture cannot read fence bytes")
            return cast(IO[Any], original_open(path, *args, **kwargs))

        monkeypatch.setattr(Path, "open", fail_fence_reads)
        monkeypatch.setattr(follow, "_FENCE_READ_PAUSE", 0)
    with pytest.raises(follow.FenceRefused, match="write fence is unreadable or invalid"):
        follow.admit(home, timeout=0)

    snapshot = {p.relative_to(home) for p in home.rglob("*")}
    assert migration.main(["migrate", "--repair-fence"]) == 0
    before = json.loads(capsys.readouterr().out)
    assert before["ready"] and before["owner"]["migrationId"] == "fixture-owner"
    assert before["writeFence"]["state"] == ("unreadable" if unreadable else "invalid")
    assert {p.relative_to(home) for p in home.rglob("*")} == snapshot

    args = ["migrate", "--repair-fence", "--confirm-fence", before["fingerprint"], "--owner-session", "fixture"]
    assert migration.main(args) == 0
    after = json.loads(capsys.readouterr().out)
    assert after["outcome"] == "repaired" and after["maintenance"]["released"]
    assert not fence.exists()
    assert Path(after["quarantine"]).read_bytes() == old
    receipt = json.loads(Path(after["receipt"]).read_text("utf-8"))
    assert receipt["before"]["fingerprint"] == before["fingerprint"]
    assert receipt["before"]["sha256"] == before["sha256"]
    assert receipt["outcome"] == "repaired" and receipt["after"]["state"] == "absent"
    if os.name == "posix":
        assert Path(after["receipt"]).parent.stat().st_mode & 0o077 == 0
    follow.admit(home, timeout=0)


def test_expiry_does_not_authorize_repair_and_reused_pid_is_identified(
    home: Path, fence: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux process incarnation probe")
    clock = follow.now()
    monkeypatch.setattr(follow, "now", lambda: clock + 121)
    report = repair.repair(home, None)
    assert report["writeFence"]["state"] == "inactive"
    assert report["reason"] == "fence-owner-live"
    monkeypatch.setattr(follow, "_start_ticks", lambda _pid: None)
    assert repair.repair(home, None)["reason"] == "fence-owner-unknown"
    monkeypatch.setattr(follow, "_start_ticks", lambda _pid: 124)
    report = repair.repair(home, None)
    assert report["ready"] and report["owner"]["state"] == "reused"


@pytest.mark.skipif(sys.platform not in {"linux", "win32"}, reason="native process identity")
def test_fence_owner_exit_is_proved_across_processes(home: Path) -> None:
    subprocess.run(
        [sys.executable, "-c",
         "from pathlib import Path; from worktree_manager import footprint_follow as f; "
         "f.raise_fence(Path.home(), 'exiting-owner', 60)"],
        check=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    before = repair.repair(home, None)
    assert before["ready"] and before["owner"]["state"] in {"exited", "reused"}, before


def test_repair_refuses_obstruction_and_malformed_legacy_fence(home: Path) -> None:
    path = follow.folder(home) / "fence"
    path.mkdir(parents=True)
    assert repair.repair(home, None)["reason"] == "fence-object-unproved"
    path.rmdir()
    path.write_bytes(b"old broken fence")
    result = repair.repair(home, "not-a-valid-confirmation", "fixture")
    assert result["outcome"] == "refused" and result["reason"] == "fence-owner-unproved"
    assert path.read_bytes() == b"old broken fence"
    assert not detached.runner_dir(home).exists()


def test_repair_refuses_maintenance_and_indeterminate_runner(
    home: Path, fence: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(owners, "process_state", lambda *_: "exited")
    before = repair.repair(home, None)
    maintenance = migration.Maintenance(home, "keeper", "fixture maintenance")
    maintenance.enter(120)
    try:
        report = repair.repair(home, before["fingerprint"], "repairer")
        assert report["reason"] == "maintenance-held"
        assert fence.exists() and maintenance.marker.exists()
    finally:
        maintenance.release()

    state = detached._update(home, status="launch-uncertain", pid=None)
    report = repair.repair(home, before["fingerprint"], "repairer")
    assert report["reason"] == "runner-uncertain"
    assert detached.read_state(home) == state
    assert fence.exists()


def test_repair_refuses_replaced_object_even_with_identical_bytes(
    home: Path, fence: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(owners, "process_state", lambda *_: "exited")
    before = repair.repair(home, None)
    content = fence.read_bytes()
    enter = migration.Maintenance.enter

    def replace_before_action(maintenance: migration.Maintenance, seconds: int) -> None:
        enter(maintenance, seconds)
        follow._write(fence, content)

    monkeypatch.setattr(migration.Maintenance, "enter", replace_before_action)
    report = repair.repair(home, before["fingerprint"], "repairer")
    assert report["outcome"] == "refused" and report["reason"] == "fence-changed"
    assert fence.read_bytes() == content
    assert not Path(report["quarantine"]).exists()
    assert report["maintenance"]["released"]


def test_repair_preserves_selector_recovery_hold(
    home: Path, fence: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(owners, "process_state", lambda *_: "exited")
    follow.hold_recovery(home, "other-rollback")
    migration.selector_path(home).write_bytes(b"unreadable selector")
    before = repair.repair(home, None)
    assert repair.repair(home, before["fingerprint"], "fixture")["outcome"] == "repaired"
    assert not fence.exists()
    with pytest.raises(follow.FenceRefused, match="other-rollback.*selector unreadable"):
        follow.admit(home, timeout=0)


def test_an_interrupted_publication_keeps_the_current_witness(
    home: Path, fence: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    replace = follow._replace
    before = owners.read(fence)

    def interrupted(source: str, target: Path, attempts: int = 40) -> None:
        if target == fence:
            raise PermissionError("fixture publication blocked")
        replace(source, target, attempts)

    monkeypatch.setattr(follow, "_replace", interrupted)
    with pytest.raises(PermissionError):
        follow.extend_fence(home, "fixture-owner", 120)
    assert owners.read(fence) == before
