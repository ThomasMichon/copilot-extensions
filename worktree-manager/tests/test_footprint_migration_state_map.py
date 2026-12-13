"""footprint migrate: what the state map covers, and how files are copied and reconciled."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from _footprint_migration_fixtures import (
    FakeSteps,
    crash_leave_wal,
    database,
    isolate_home,
    journal,
    legacy_profile,
    link_directory,
    mode,
    nothing_running,
    rows,
    run,
    tree,
    write,
)

from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_copy as copying
from worktree_manager import footprint_migration_state as states

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return isolate_home(tmp_path, monkeypatch)


def _apps(home: Path) -> Path:
    return home / ".copilot-extensions" / "apps"


def test_durable_drop_in_directories_move_and_generated_registries_do_not(home: Path) -> None:
    legacy_profile(home)
    write(home / ".agent-bridge" / "providers.d" / "relay.yaml", "relay: on\n")
    write(home / ".agent-logger" / "cold-store-providers.d" / "blob.yaml", "blob: on\n")
    write(home / ".agent-worktrees" / "config.d" / "local.yaml", "local: on\n")
    write(home / ".agent-worktrees" / "config.d" / "cache.yaml", "ttl: 60\n")
    write(home / ".agent-bridge" / "cache" / "entry.json", "{}\n")
    write(home / ".agent-worktrees" / "worktree-status-cache.sqlite3", "rows\n")
    write(home / ".agent-worktrees" / "control-plane-providers.d" / "p.yaml", "p: on\n")
    write(home / ".agent-worktrees" / "status-monitor.d" / "s.json", "{}\n")

    result = run(migration.apply, home, FakeSteps(home))

    assert result["outcome"] == "applied", result
    apps = _apps(home)
    assert (apps / "agent-bridge" / "providers.d" / "relay.yaml").is_file()
    assert (apps / "agent-logger" / "cold-store-providers.d" / "blob.yaml").is_file()
    registry = home / ".copilot-extensions" / "registry"
    assert (registry / "config.d" / "local.yaml").read_text(encoding="utf-8") == "local: on\n"
    assert (registry / "config.d" / "cache.yaml").read_text(encoding="utf-8") == "ttl: 60\n"
    assert not (apps / "agent-bridge" / "cache").exists()
    assert not (registry / "worktree-status-cache.sqlite3").exists()
    assert not (apps / "agent-worktrees" / "worktree-status-cache.sqlite3").exists()
    assert not (apps / "agent-worktrees" / "control-plane-providers.d").exists()
    assert not (apps / "agent-worktrees" / "status-monitor.d").exists()


def test_service_runtime_markers_stay_with_the_footprint_that_wrote_them(home: Path) -> None:
    legacy_profile(home)
    bridge = home / ".agent-bridge"
    for name in ("active.json", "relay-port", "update-in-progress",
                 "update-in-progress.refcount", ".ensure-attempt"):
        write(bridge / name, "7004\n")
    write(home / ".agent-mcp" / "serve.sock.endpoint", "pipe\n")
    write(home / ".demo" / "active.json", '{"project": 1}\n')
    # Only an application root's entries are runtime; nested and project files move.
    write(bridge / "config.d" / ".ensure-policy.yaml", "nested: 1\n")
    write(home / ".demo" / ".ensure-settings.json", '{"project": 2}\n')

    result = run(migration.apply, home, FakeSteps(home))

    assert result["outcome"] == "applied", result
    apps = _apps(home)
    for name in ("active.json", "relay-port", "update-in-progress",
                 "update-in-progress.refcount", ".ensure-attempt"):
        assert not (apps / "agent-bridge" / name).exists(), name
    assert not (apps / "agent-mcp" / "serve.sock.endpoint").exists()
    project = home / ".copilot-extensions" / "repos" / "demo" / "active.json"
    assert project.read_text(encoding="utf-8") == '{"project": 1}\n'
    nested = apps / "agent-bridge" / "config.d" / ".ensure-policy.yaml"
    assert nested.read_text(encoding="utf-8") == "nested: 1\n"
    assert (project.parent / ".ensure-settings.json").read_text(encoding="utf-8") == '{"project": 2}\n'


def test_rollback_never_copies_back_a_runtime_marker_an_earlier_apply_recorded(
    home: Path,
) -> None:
    legacy_profile(home)
    write(home / ".agent-bridge" / "relay-port", "50227\n")
    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied
    # An apply journaled before the marker was excluded recorded it as copied.
    marker = _apps(home) / "agent-bridge" / "relay-port"
    write(marker, "50227\n")
    journal = states.migration_dir(home, applied["migrationId"]) / "journal.json"
    record = json.loads(journal.read_text(encoding="utf-8"))
    record["entries"].append({
        "source": str(home / ".agent-bridge" / "relay-port"), "target": str(marker),
        "kind": "file", "sha256Before": copying.sha256(marker), "sha256After": copying.sha256(marker),
    })
    journal.write_text(json.dumps(record), encoding="utf-8")
    # The incoming bridge rewrote its own port during the soak.
    write(marker, "51095\n")

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert (home / ".agent-bridge" / "relay-port").read_text(encoding="utf-8") == "50227\n"


def test_rollback_carries_back_a_project_registered_during_the_soak(home: Path) -> None:
    legacy_profile(home)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    suite = home / ".copilot-extensions"
    write(suite / "registry" / "projects.yaml", (
        "projects:\n  demo:\n    config_dir: ~/.demo\n"
        f"  fresh:\n    config_dir: {(suite / 'repos' / 'fresh').as_posix()}\n"
    ))
    write(suite / "repos" / "fresh" / "config.yaml", "project: fresh\n")
    write(suite / "repos" / "fresh" / "worktrees" / "x.json", '{"id": "x"}\n')

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert (home / ".fresh" / "config.yaml").read_text(encoding="utf-8") == "project: fresh\n"
    assert (home / ".fresh" / "worktrees" / "x.json").is_file()
    assert "fresh:" in (home / ".agent-worktrees" / "projects.yaml").read_text(encoding="utf-8")


def test_rollback_carries_back_state_of_an_app_without_a_legacy_root(home: Path) -> None:
    legacy_profile(home)
    assert not (home / ".agent-index").exists()
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    write(_apps(home) / "agent-index" / "x.json", "{}\n")

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert (home / ".agent-index" / "x.json").is_file()


def test_unreadable_state_directory_refuses_instead_of_reading_as_empty(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    before = tree(home)
    blocked = os.path.normcase(str(home / ".agent-dispatch"))
    scandir = os.scandir

    def denying_scandir(path: Any = ".") -> Any:
        if os.path.normcase(os.fspath(path)) == blocked:
            raise PermissionError(13, "Permission denied", os.fspath(path))
        return scandir(path)

    steps = FakeSteps(home)
    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", denying_scandir)
        result = run(migration.apply, home, steps)

    assert result["outcome"] == "refused", result
    assert any(r["reason"] == "state-scan-failed" for r in result["refusals"])
    assert steps.calls == ["preflight"]
    assert tree(home) == before


@posix_only
def test_private_files_and_directories_keep_their_modes_both_ways(home: Path) -> None:
    legacy_profile(home)
    auth = write(home / ".agent-bridge" / "auth.yaml", "token: secret\n")
    secrets_dir = home / ".agent-bridge" / "secrets"
    write(secrets_dir / "key", "k\n")
    os.chmod(auth, 0o600)
    os.chmod(secrets_dir / "key", 0o600)
    os.chmod(secrets_dir, 0o700)
    previous = os.umask(0o022)
    try:
        assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
        bridge = _apps(home) / "agent-bridge"
        assert mode(bridge / "auth.yaml") == 0o600
        assert mode(bridge / "secrets") == 0o700
        assert mode(bridge / "secrets" / "key") == 0o600
        write(bridge / "auth.yaml", "token: rotated\n")
        vault = bridge / "vault"
        write(vault / "entry", "e\n")
        os.chmod(vault / "entry", 0o600)
        os.chmod(vault, 0o700)
        assert run(migration.rollback, home, FakeSteps(home))["outcome"] == "rolled-back"
    finally:
        os.umask(previous)

    assert auth.read_text(encoding="utf-8") == "token: rotated\n"
    assert mode(auth) == 0o600
    assert mode(home / ".agent-bridge" / "vault") == 0o700
    assert mode(home / ".agent-bridge" / "vault" / "entry") == 0o600


def test_copy_moves_aside_a_crash_left_wal_beside_the_replaced_database(tmp_path: Path) -> None:
    source = database(tmp_path / "source" / "tasks.sqlite3", "fresh")
    target = database(tmp_path / "target" / "tasks.sqlite3", "stale")
    crash_leave_wal(target, "stale-in-wal")
    aside = tmp_path / "aside"

    result = copying.copy_file(
        source, target, source_root=source.parent, target_root=target.parent, aside=aside,
    )

    assert not Path(f"{target}-wal").exists()
    assert (aside / "tasks.sqlite3-wal").is_file()
    assert "tasks.sqlite3-wal" in [Path(entry["movedTo"]).name for entry in result["displaced"]]
    assert rows(target) == ["fresh"]


def test_crash_left_wal_survives_apply_soak_rollback_and_reapply(home: Path) -> None:
    legacy_profile(home)
    legacy = home / ".agent-dispatch" / "tasks.sqlite3"
    crash_leave_wal(legacy, "crash")
    legacy_main = copying.sha256(legacy)

    applied = run(migration.apply, home, FakeSteps(home))

    assert applied["outcome"] == "applied", applied
    assert copying.sha256(legacy) == legacy_main
    new = _apps(home) / "agent-dispatch" / "tasks.sqlite3"
    assert rows(new) == ["first", "crash"]
    database(new, "soak")
    crash_leave_wal(new, "late")

    rolled = run(migration.rollback, home, FakeSteps(home))

    assert rolled["outcome"] == "rolled-back", rolled
    assert rows(legacy) == ["first", "crash", "soak", "late"]

    again = run(migration.apply, home, FakeSteps(home))

    assert again["outcome"] == "applied", again
    assert rows(new) == ["first", "crash", "soak", "late"]


def test_rollback_keeps_a_legacy_commit_left_only_in_its_wal(home: Path) -> None:
    legacy_profile(home)
    legacy = home / ".agent-dispatch" / "tasks.sqlite3"
    connection = sqlite3.connect(legacy)
    connection.execute("pragma journal_mode=wal")
    connection.close()
    assert not Path(f"{legacy}-wal").exists()

    applied = run(migration.apply, home, FakeSteps(home))

    assert applied["outcome"] == "applied", applied
    database(_apps(home) / "agent-dispatch" / "tasks.sqlite3", "soak")
    legacy_main = copying.sha256(legacy)
    crash_leave_wal(legacy, "legacy-only")
    assert copying.sha256(legacy) == legacy_main

    rolled = run(migration.rollback, home, FakeSteps(home))

    assert rolled["outcome"] == "rolled-back", rolled
    assert rows(legacy) == ["first", "soak"]
    [entry] = [item for item in journal(rolled)["entries"] if item["target"] == str(legacy)]
    displaced = {Path(item["movedTo"]).name: Path(item["movedTo"]) for item in entry["displaced"]}
    assert {"tasks.sqlite3", "tasks.sqlite3-wal"} <= set(displaced)
    assert rows(displaced["tasks.sqlite3"]) == ["first", "legacy-only"]


def test_destination_through_a_link_refuses_before_anything_moves(
    home: Path, tmp_path: Path,
) -> None:
    legacy_profile(home)
    outside = tmp_path / "outside"
    link_directory(_apps(home) / "agent-dispatch", outside)
    steps = FakeSteps(home)

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "refused", result
    linked = [r for r in result["refusals"] if r["reason"] == "destination-indirect"]
    assert linked and Path(linked[0]["path"]) == _apps(home) / "agent-dispatch"
    assert steps.calls == ["preflight"]
    assert list(outside.iterdir()) == []


def test_linked_project_root_refuses_and_nested_links_are_reported(
    home: Path, tmp_path: Path,
) -> None:
    legacy_profile(home)
    demo = home / ".demo"
    shutil.rmtree(demo)
    write(tmp_path / "elsewhere" / "config.yaml", "project: demo\n")
    link_directory(demo, tmp_path / "elsewhere")
    nested = home / ".agent-dispatch" / "linked"
    write(tmp_path / "shared" / "data.json", "{}\n")
    link_directory(nested, tmp_path / "shared")

    plan = migration.plan(home, FakeSteps(home), enumerator=nothing_running)

    refusals = [r for r in plan["refusals"] if r["reason"] == "project-root-indirect"]
    assert [r["project"] for r in refusals] == ["demo"]
    dispatch = [
        root for root in plan["stateMap"]["roots"]
        if root["app"] == "agent-dispatch" and root["kind"] == "app"
    ]
    assert dispatch[0]["indirect"] == [str(nested)]


def test_reapply_quarantines_files_deleted_on_legacy_since_rollback(home: Path) -> None:
    legacy_profile(home)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    assert run(migration.rollback, home, FakeSteps(home))["outcome"] == "rolled-back"
    (home / ".agent-dispatch" / "config.yaml").unlink()

    result = run(migration.apply, home, FakeSteps(home))

    assert result["outcome"] == "applied", result
    stale = _apps(home) / "agent-dispatch" / "config.yaml"
    assert not stale.exists()
    quarantined = journal(result)["quarantined"]
    assert [entry["path"] for entry in quarantined] == [str(stale)]
    moved = Path(quarantined[0]["movedTo"])
    assert moved.read_text(encoding="utf-8") == "mode: queue\n"

def test_rollback_does_not_follow_a_copied_folder_that_became_a_link(
    home: Path, tmp_path: Path,
) -> None:
    legacy_profile(home)
    legacy = write(home / ".agent-dispatch" / "queues" / "q.json", '{"q": 1}\n')
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    queues = _apps(home) / "agent-dispatch" / "queues"
    shutil.rmtree(queues)
    write(tmp_path / "outside" / "q.json", '{"q": "external"}\n')
    link_directory(queues, tmp_path / "outside")

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert legacy.read_text(encoding="utf-8") == '{"q": 1}\n'
    recorded = journal(result)
    assert str(queues) in recorded["skippedIndirect"]
    assert str(legacy) not in [entry["target"] for entry in recorded["entries"]]


@posix_only
def test_private_legacy_root_stays_private_in_existing_destinations_and_journal(
    home: Path,
) -> None:
    legacy_profile(home)
    dispatch = home / ".agent-dispatch"
    os.chmod(dispatch, 0o700)
    prestaged = _apps(home) / "agent-dispatch"
    prestaged.mkdir(parents=True)
    os.chmod(prestaged, 0o755)
    previous = os.umask(0o022)
    try:
        assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
        assert mode(prestaged) == 0o700
        write(prestaged / "config.yaml", "mode: soak\n")
        write(dispatch / "config.yaml", "mode: edited-on-legacy\n")
        result = run(migration.rollback, home, FakeSteps(home))
    finally:
        os.umask(previous)

    assert result["outcome"] == "rolled-back", result
    moved = [
        Path(item["movedTo"]) for entry in journal(result)["entries"]
        for item in entry.get("displaced", [])
    ]
    assert [path.read_text(encoding="utf-8") for path in moved] == ["mode: edited-on-legacy\n"]
    assert mode(moved[0].parent) == 0o700


class _RegistersDuringQuiesce(FakeSteps):
    """Finishes a project registration while services are being quiesced."""

    def __init__(self, home: Path, register: Callable[[], object]) -> None:
        super().__init__(home)
        self.register = register

    def quiesce(self, context: migration.Context) -> dict[str, Any]:
        result = super().quiesce(context)
        self.register()
        return result


def test_project_registered_during_quiesce_is_copied_with_the_registry(home: Path) -> None:
    legacy_profile(home)
    suite = home / ".copilot-extensions"

    def register() -> None:
        write(home / ".agent-worktrees" / "projects.yaml", (
            "projects:\n  demo:\n    config_dir: ~/.demo\n  late:\n    config_dir: ~/.late\n"
        ))
        write(home / ".late" / "config.yaml", "project: late\n")

    result = run(migration.apply, home, _RegistersDuringQuiesce(home, register))

    assert result["outcome"] == "applied", result
    assert "late:" in (suite / "registry" / "projects.yaml").read_text(encoding="utf-8")
    assert (suite / "repos" / "late" / "config.yaml").read_text(encoding="utf-8") == (
        "project: late\n"
    )


def test_project_registered_during_rollback_quiesce_is_carried_back(home: Path) -> None:
    legacy_profile(home)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    suite = home / ".copilot-extensions"

    def register() -> None:
        write(suite / "registry" / "projects.yaml", (
            "projects:\n  demo:\n    config_dir: ~/.demo\n"
            f"  late:\n    config_dir: {(suite / 'repos' / 'late').as_posix()}\n"
        ))
        write(suite / "repos" / "late" / "config.yaml", "project: late\n")

    result = run(migration.rollback, home, _RegistersDuringQuiesce(home, register))

    assert result["outcome"] == "rolled-back", result
    assert (home / ".late" / "config.yaml").read_text(encoding="utf-8") == "project: late\n"


def test_project_root_snapshots_round_trip_while_application_scaffolding_stays(
    home: Path,
) -> None:
    legacy_profile(home)
    write(home / ".demo" / "snapshots" / "keep.json", '{"keep": 1}\n')
    write(home / ".demo" / "resolve-runtime.ps1", "# project data\n")
    write(home / ".agent-dispatch" / "snapshots" / "slot.json", "{}\n")
    suite = home / ".copilot-extensions"

    applied = run(migration.apply, home, FakeSteps(home))

    assert applied["outcome"] == "applied", applied
    project = suite / "repos" / "demo"
    assert (project / "snapshots" / "keep.json").read_text(encoding="utf-8") == '{"keep": 1}\n'
    assert (project / "resolve-runtime.ps1").is_file()
    targets = {Path(entry["target"]) for entry in journal(applied)["entries"]}
    assert project / "snapshots" / "keep.json" in targets
    assert not (_apps(home) / "agent-dispatch" / "snapshots").exists()
    write(project / "snapshots" / "fresh.json", '{"fresh": 1}\n')

    rolled = run(migration.rollback, home, FakeSteps(home))

    assert rolled["outcome"] == "rolled-back", rolled
    assert (home / ".demo" / "snapshots" / "fresh.json").read_text(encoding="utf-8") == (
        '{"fresh": 1}\n'
    )
    assert (home / ".demo" / "snapshots" / "keep.json").is_file()


def test_project_registered_at_an_application_root_refuses(home: Path) -> None:
    legacy_profile(home)
    write(home / ".agent-worktrees" / "projects.yaml", (
        "projects:\n  demo:\n    config_dir: ~/.demo\n"
        "  agent-index:\n    config_dir: ~/.agent-index\n"
    ))
    write(home / ".agent-index" / "config.yaml", "project: agent-index\n")
    write(home / ".agent-index" / "worktrees" / "w.json", '{"id": "w"}\n')
    before = tree(home)
    steps = FakeSteps(home)

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "refused", result
    refused = [r for r in result["refusals"] if r["reason"] == "project-root-is-application-root"]
    assert [r["project"] for r in refused] == ["agent-index"]
    assert steps.calls == ["preflight"]
    assert tree(home) == before


def test_retry_after_a_failed_copy_refuses_foreign_state_at_an_unwritten_target(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    real = copying.copy_file
    copies: list[Path] = []

    def failing_after_one(source: Path, target: Path, **options: Any) -> dict[str, Any]:
        if copies:
            raise OSError(5, "Input/output error", str(source))
        copies.append(target)
        return real(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(states, "copy_file", failing_after_one)
        failed = run(migration.apply, home, FakeSteps(home))

    assert failed["outcome"] == "failed", failed
    entries = journal(failed)["entries"]
    written, planned = Path(entries[0]["target"]), Path(entries[1]["target"])
    assert written.is_file() and not planned.exists()
    write(planned, "foreign\n")
    steps = FakeSteps(home)

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "refused", result
    foreign = [r for r in result["refusals"] if r["reason"] == "target-has-foreign-state"]
    assert foreign[0]["paths"] == [str(planned)]
    assert steps.calls == ["preflight"]
    assert planned.read_text(encoding="utf-8") == "foreign\n"

def test_state_appearing_at_a_planned_target_during_quiesce_is_not_overwritten(
    home: Path,
) -> None:
    legacy_profile(home)
    planned = _apps(home) / "agent-dispatch" / "config.yaml"

    result = run(migration.apply, home, _RegistersDuringQuiesce(
        home, lambda: write(planned, "foreign\n"),
    ))

    assert result["outcome"] == "failed", result
    assert "no journal accounts for" in result["error"]
    assert planned.read_text(encoding="utf-8") == "foreign\n"


def test_quarantine_moves_a_database_with_its_uncheckpointed_log(home: Path) -> None:
    legacy_profile(home)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    new = _apps(home) / "agent-dispatch" / "tasks.sqlite3"
    crash_leave_wal(new, "soak")
    assert run(migration.rollback, home, FakeSteps(home))["outcome"] == "rolled-back"
    legacy = home / ".agent-dispatch" / "tasks.sqlite3"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{legacy}{suffix}").unlink(missing_ok=True)

    again = run(migration.apply, home, FakeSteps(home))

    assert again["outcome"] == "applied", again
    assert not Path(f"{new}-wal").exists()
    moved = [e for e in journal(again)["quarantined"] if e["path"] == str(new)]
    assert [Path(s["movedTo"]).name for s in moved[0]["sidecars"]][:1] == [f"{new.name}-wal"]
    assert rows(Path(moved[0]["movedTo"])) == ["first", "soak"]


def test_rollback_retry_replaces_its_own_earlier_write_after_the_soak_reverted_it(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    config = _apps(home) / "agent-dispatch" / "config.yaml"
    write(config, "mode: soak\n")
    write(_apps(home) / "agent-dispatch" / "extra.json", "{}\n")
    real = copying.copy_file
    copies: list[Path] = []

    def failing_after_one(source: Path, target: Path, **options: Any) -> dict[str, Any]:
        if copies:
            raise OSError(5, "Input/output error", str(source))
        copies.append(target)
        return real(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(states, "copy_file", failing_after_one)
        failed = run(migration.rollback, home, FakeSteps(home))

    assert failed["outcome"] == "failed", failed
    legacy = home / ".agent-dispatch"
    assert (legacy / "config.yaml").read_text(encoding="utf-8") == "mode: soak\n"
    write(config, "mode: queue\n")
    edited = write(home / ".demo" / "worktrees" / "abc.json", '{"id": "edited"}\n')

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert (legacy / "config.yaml").read_text(encoding="utf-8") == "mode: queue\n"
    assert edited.read_text(encoding="utf-8") == '{"id": "edited"}\n'
    assert (legacy / "extra.json").read_text(encoding="utf-8") == "{}\n"


class _Corrupting:
    """A writer that changes the bytes it is given, as a faulty disk might."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    def __enter__(self) -> _Corrupting:
        return self

    def __exit__(self, *exc: object) -> None:
        self.inner.close()

    def write(self, data: bytes) -> int:
        written: int = self.inner.write(data.upper())
        return written

    def flush(self) -> None:
        self.inner.flush()

    def fileno(self) -> int:
        number: int = self.inner.fileno()
        return number


def test_plain_copy_whose_staged_bytes_differ_from_the_source_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = write(tmp_path / "legacy" / "config.yaml", "mode: queue\n")
    target = tmp_path / "new" / "config.yaml"
    real = os.fdopen

    def corrupting_fdopen(fd: int, *args: Any, **kwargs: Any) -> _Corrupting:
        return _Corrupting(real(fd, *args, **kwargs))

    with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="staged copy"):
        patch.setattr(os, "fdopen", corrupting_fdopen)
        copying.copy_file(
            source, target, source_root=source.parent, target_root=target.parent,
            aside=tmp_path / "aside",
        )

    assert not target.exists()
    assert list(target.parent.iterdir()) == []
    assert source.read_text(encoding="utf-8") == "mode: queue\n"


@posix_only
def test_rollback_carries_back_restrictions_added_during_the_soak(home: Path) -> None:
    legacy_profile(home)
    auth = write(home / ".agent-bridge" / "auth.yaml", "token: x\n")
    os.chmod(auth, 0o644)
    os.chmod(home / ".agent-dispatch", 0o755)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    os.chmod(_apps(home) / "agent-bridge" / "auth.yaml", 0o600)
    os.chmod(_apps(home) / "agent-dispatch", 0o700)
    independent = home / ".demo" / "config.yaml"
    os.chmod(independent, 0o600)

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert mode(auth) == 0o600
    assert mode(home / ".agent-dispatch") == 0o700
    assert mode(independent) == 0o600
    assert auth.read_text(encoding="utf-8") == "token: x\n"
    narrowed = {entry["path"] for entry in journal(result)["narrowed"]}
    assert {str(auth), str(home / ".agent-dispatch")} <= narrowed
    assert str(independent) not in narrowed


@posix_only
def test_rollback_replacing_a_file_keeps_a_restriction_legacy_gained_since_apply(
    home: Path,
) -> None:
    legacy_profile(home)
    auth = write(home / ".agent-bridge" / "auth.yaml", "token: x\n")
    os.chmod(auth, 0o644)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"
    os.chmod(auth, 0o600)
    write(_apps(home) / "agent-bridge" / "auth.yaml", "token: rotated\n")

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert auth.read_text(encoding="utf-8") == "token: rotated\n"
    assert mode(auth) == 0o600


class _Killed(BaseException):
    """The process dying mid-migration: nothing in the migration can catch it."""


def test_rollback_after_a_same_second_retry_uses_the_apply_that_succeeded(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    config = home / ".agent-dispatch" / "config.yaml"
    # The abandoned attempt's name sorts after the retry's within the same second.
    suffixes = iter(["ffffffff", "00000000", "77777777"])
    monkeypatch.setattr(states, "utc_now", lambda: "2026-12-08T10:00:00Z")
    monkeypatch.setattr(migration, "secrets", SimpleNamespace(token_hex=lambda _n: next(suffixes)))

    def killed(*_args: object, **_kwargs: object) -> dict[str, Any]:
        raise _Killed

    with monkeypatch.context() as patch, pytest.raises(_Killed):
        patch.setattr(migration, "_switch_and_verify", killed)
        run(migration.apply, home, FakeSteps(home))
    write(config, "mode: retry\n")
    retried = run(migration.apply, home, FakeSteps(home))
    assert retried["outcome"] == "applied", retried
    write(_apps(home) / "agent-dispatch" / "config.yaml", "mode: queue\n")

    result = run(migration.rollback, home, FakeSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert journal(result)["revertsMigrationId"] == retried["migrationId"]
    assert config.read_text(encoding="utf-8") == "mode: queue\n"


def test_copy_makes_the_file_and_every_directory_it_created_durable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = write(tmp_path / "legacy" / "state" / "tasks.json", "{}\n")
    target_root = tmp_path / "home" / "apps" / "agent-dispatch"
    target = target_root / "state" / "tasks.json"
    synced: list[Path] = []
    monkeypatch.setattr(copying, "_sync_directory", synced.append)

    copying.copy_file(
        source, target, source_root=source.parent.parent, target_root=target_root,
        aside=tmp_path / "aside",
    )

    # The file's own entry, and the entry of each directory created on the way to it.
    assert set(synced) == {
        target.parent, target_root, target_root.parent, tmp_path / "home", tmp_path,
    }


def test_copied_state_is_durable_before_the_selector_switches(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_profile(home)
    synced: list[Path] = []
    monkeypatch.setattr(copying, "_sync_directory", synced.append)
    at_switch: list[set[Path]] = []
    real = migration.write_selector

    def recording(target_home: Path, value: str) -> None:
        at_switch.append(set(synced))
        real(target_home, value)

    monkeypatch.setattr(migration, "write_selector", recording)

    result = run(migration.apply, home, FakeSteps(home))

    assert result["outcome"] == "applied", result
    targets = [Path(entry["target"]) for entry in journal(result)["entries"]]
    assert targets
    durable = at_switch[0]
    assert {target.parent for target in targets} <= durable
    assert _apps(home).parent in durable


def test_e29_manager_disposable_source_caches_excluded_both_ways(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E29: manager-source/ and runtime-sources/ under worktree-manager never plan or copy."""
    legacy_profile(home)
    mgr_legacy = home / ".worktree-manager"
    # Disposable Manager caches (including nested trees) must be pruned at depth 1.
    write(mgr_legacy / "manager-source" / "repo" / "blob.bin", "x" * 1024)
    write(mgr_legacy / "runtime-sources" / "prepared" / "pkg.whl", "y" * 1024)
    # Durable Manager state must still migrate in both directions.
    write(mgr_legacy / "config.yaml", "channel: dev\n")
    write(mgr_legacy / "automatic-updates" / "state.json", '{"enabled": true}\n')
    write(mgr_legacy / "seed-history" / "seed.json", '{"seed": 1}\n')
    # Same-named folders inside a project root remain ordinary project state.
    write(home / ".demo" / "manager-source" / "keep.txt", "project-1\n")
    write(home / ".demo" / "runtime-sources" / "keep.txt", "project-2\n")

    # Verify walk() never even enters manager-source/ or runtime-sources/ (O(1) prune).
    real_scandir = os.scandir
    scanned: list[str] = []

    def tracking_scandir(path: Any = ".") -> Any:
        scanned.append(os.path.normcase(os.fspath(path)))
        return real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", tracking_scandir)
        plan = migration.plan(home, FakeSteps(home), enumerator=nothing_running)

    mgr_row = next(r for r in plan["stateMap"]["roots"] if r["app"] == "worktree-manager")
    assert {"manager-source", "runtime-sources"} <= set(mgr_row["skip"])
    assert not any(
        entry.endswith((os.sep + "manager-source", os.sep + "runtime-sources"))
        and ".worktree-manager" in entry
        for entry in scanned
    )

    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied

    mgr_new = _apps(home) / "worktree-manager"
    assert not (mgr_new / "manager-source").exists()
    assert not (mgr_new / "runtime-sources").exists()
    assert (mgr_new / "config.yaml").read_text(encoding="utf-8") == "channel: dev\n"
    assert (mgr_new / "automatic-updates" / "state.json").read_text(encoding="utf-8") == (
        '{"enabled": true}\n'
    )
    assert (mgr_new / "seed-history" / "seed.json").read_text(encoding="utf-8") == '{"seed": 1}\n'
    demo_new = home / ".copilot-extensions" / "repos" / "demo"
    assert (demo_new / "manager-source" / "keep.txt").read_text(encoding="utf-8") == "project-1\n"
    assert (demo_new / "runtime-sources" / "keep.txt").read_text(encoding="utf-8") == "project-2\n"

    # Caches created on the new side during soak are neither foreign state nor copied back.
    write(mgr_new / "manager-source" / "soak.bin", "soak-cache\n")
    write(mgr_new / "runtime-sources" / "prepared" / "soak.whl", "soak-wheel\n")
    write(mgr_new / "automatic-updates" / "state.json", '{"enabled": false}\n')
    write(demo_new / "manager-source" / "keep.txt", "project-1-soak\n")
    assert states.foreign_state(home, states.build_map(home)) == []

    # Even if an earlier pre-fix apply journaled a cache entry, rollback skips it.
    applied_journal_path = states.migration_dir(home, applied["migrationId"]) / "journal.json"
    record = json.loads(applied_journal_path.read_text(encoding="utf-8"))
    legacy_old = write(mgr_legacy / "manager-source" / "old.bin", "legacy-old\n")
    new_old = write(mgr_new / "manager-source" / "old.bin", "soak-old\n")
    record["entries"].append({
        "source": str(legacy_old), "target": str(new_old),
        "sourceRoot": str(mgr_legacy), "targetRoot": str(mgr_new),
        "kind": "file", "sha256Before": copying.sha256(legacy_old),
        "sha256After": copying.sha256(legacy_old),
    })
    applied_journal_path.write_text(json.dumps(record), encoding="utf-8")

    rolled = run(migration.rollback, home, FakeSteps(home))
    assert rolled["outcome"] == "rolled-back", rolled
    assert not (mgr_legacy / "manager-source" / "soak.bin").exists()
    assert not (mgr_legacy / "runtime-sources" / "prepared" / "soak.whl").exists()
    assert legacy_old.read_text(encoding="utf-8") == "legacy-old\n"
    assert (mgr_legacy / "automatic-updates" / "state.json").read_text(encoding="utf-8") == (
        '{"enabled": false}\n'
    )
    assert (home / ".demo" / "manager-source" / "keep.txt").read_text(encoding="utf-8") == (
        "project-1-soak\n"
    )


def test_e30_transient_project_telemetry_subtrees_and_mux_link_cache_temp_files_excluded(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E30: project telemetry/{spool,runtime,hook-runs} and .mux-link-cache-* never plan or copy."""
    legacy_profile(home)
    demo_legacy = home / ".demo"
    # Transient telemetry directories actively written/drained by live sessions and uploaders.
    write(demo_legacy / "telemetry" / "spool" / "2026-12-13" / "32188.jsonl", '{"ev":1}\n')
    write(demo_legacy / "telemetry" / "runtime" / "0.1.0" / "upload.mjs", "// generated\n")
    write(demo_legacy / "telemetry" / "hook-runs" / "running" / "run-1.json", '{"v":1}\n')
    # Durable telemetry state and unrelated project spool files must still migrate.
    database(demo_legacy / "telemetry" / "state.db", "uploaded")
    write(demo_legacy / "telemetry" / "config.yaml", "enabled: true\n")
    write(demo_legacy / "spool" / "keep.txt", "ordinary-project-spool\n")
    # Ephemeral atomic temp file created concurrently by agent-worktrees' mux link cache.
    write(home / ".agent-worktrees" / ".mux-link-cache-7rsormi8", "[]")
    write(home / ".agent-worktrees" / "notes.txt", "durable-app-note\n")

    # Verify walk() prunes telemetry/{spool,runtime,hook-runs} before entering them.
    real_scandir = os.scandir
    scanned: list[str] = []

    def tracking_scandir(path: Any = ".") -> Any:
        scanned.append(os.path.normcase(os.fspath(path)))
        return real_scandir(path)

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", tracking_scandir)
        plan = migration.plan(home, FakeSteps(home), enumerator=nothing_running)

    assert plan["ready"] is True, plan
    for leaf in ("spool", "runtime", "hook-runs"):
        tail = os.path.normcase(os.path.join("telemetry", leaf))
        assert not any(entry.endswith(tail) for entry in scanned), (leaf, scanned)

    applied = run(migration.apply, home, FakeSteps(home))
    assert applied["outcome"] == "applied", applied

    demo_new = home / ".copilot-extensions" / "repos" / "demo"
    assert not (demo_new / "telemetry" / "spool").exists()
    assert not (demo_new / "telemetry" / "runtime").exists()
    assert not (demo_new / "telemetry" / "hook-runs").exists()
    assert rows(demo_new / "telemetry" / "state.db") == ["uploaded"]
    assert (demo_new / "telemetry" / "config.yaml").read_text(encoding="utf-8") == "enabled: true\n"
    assert (demo_new / "spool" / "keep.txt").read_text(encoding="utf-8") == (
        "ordinary-project-spool\n"
    )
    aw_new = _apps(home) / "agent-worktrees"
    assert not (aw_new / ".mux-link-cache-7rsormi8").exists()
    assert not (home / ".copilot-extensions" / "registry" / ".mux-link-cache-7rsormi8").exists()
    assert (aw_new / "notes.txt").read_text(encoding="utf-8") == "durable-app-note\n"

    # Transient files written during the soak are neither foreign state nor rolled back.
    write(demo_new / "telemetry" / "spool" / "2026-12-13" / "99999.jsonl", '{"ev":2}\n')
    write(demo_new / "telemetry" / "runtime" / "0.2.0" / "upload.mjs", "// soak\n")
    write(demo_new / "telemetry" / "hook-runs" / "done" / "run-2.json", '{"v":1}\n')
    write(aw_new / ".mux-link-cache-soak1234", "[]")
    database(demo_new / "telemetry" / "state.db", "soak-row")
    write(demo_new / "telemetry" / "config.yaml", "enabled: false\n")
    assert states.foreign_state(home, states.build_map(home)) == []

    # Pre-fix journal entries for transient telemetry spool files are skipped on rollback.
    applied_journal_path = states.migration_dir(home, applied["migrationId"]) / "journal.json"
    record = json.loads(applied_journal_path.read_text(encoding="utf-8"))
    legacy_old = write(demo_legacy / "telemetry" / "spool" / "2026-12-12" / "1.jsonl", "old\n")
    new_old = write(demo_new / "telemetry" / "spool" / "2026-12-12" / "1.jsonl", "changed\n")
    record["entries"].append({
        "source": str(legacy_old), "target": str(new_old),
        "sourceRoot": str(demo_legacy), "targetRoot": str(demo_new),
        "kind": "file", "sha256Before": copying.sha256(legacy_old),
        "sha256After": copying.sha256(legacy_old),
    })
    applied_journal_path.write_text(json.dumps(record), encoding="utf-8")

    rolled = run(migration.rollback, home, FakeSteps(home))
    assert rolled["outcome"] == "rolled-back", rolled
    assert not (demo_legacy / "telemetry" / "spool" / "2026-12-13" / "99999.jsonl").exists()
    assert not (demo_legacy / "telemetry" / "runtime" / "0.2.0").exists()
    assert not (demo_legacy / "telemetry" / "hook-runs" / "done").exists()
    assert not (home / ".agent-worktrees" / ".mux-link-cache-soak1234").exists()
    assert legacy_old.read_text(encoding="utf-8") == "old\n"
    assert rows(demo_legacy / "telemetry" / "state.db") == ["uploaded", "soak-row"]
    assert (demo_legacy / "telemetry" / "config.yaml").read_text(encoding="utf-8") == (
        "enabled: false\n"
    )


