"""footprint migrate forwards the outgoing resolvers live sessions call by path."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest
from _footprint_migration_fixtures import (
    FakeSteps,
    isolate_home,
    legacy_profile,
    run,
    selector,
)

from worktree_manager import footprint_follow as follow
from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_forwarding as forwarding
from worktree_manager import footprint_migration_processes as processes
from worktree_manager import footprint_migration_services as services
from worktree_manager import footprint_migration_state as states

VERSION = "9.9.9"
OLD = {"resolve-runtime.ps1": b"# legacy resolver\r\n$AwPy = $null\r\n",
       "resolve-runtime.sh": b"#!/bin/sh\n# legacy resolver\n"}
NEW = {"resolve-runtime.ps1": b"# footprint-follow: 1\r\n# new resolver\r\n",
       "resolve-runtime.sh": b"#!/bin/sh\n# footprint-follow: 1\n# new resolver\n"}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Synthetic-Footprint-Test")
    return isolate_home(tmp_path, monkeypatch)


class StagingSteps(FakeSteps):
    """Reports the staged agent-worktrees version, as the real stage step does."""

    def stage(self, context: migration.Context) -> dict[str, Any]:
        self.calls.append("stage")
        return {"status": "staged", "apps": [{"app": "agent-worktrees", "version": VERSION}]}


def _bin(home: Path) -> Path:
    return home / ".agent-worktrees" / "bin"


def _legacy_resolvers(home: Path, contents: dict[str, bytes] = OLD) -> None:
    _bin(home).mkdir(parents=True, exist_ok=True)
    for name, data in contents.items():
        (_bin(home) / name).write_bytes(data)
    if os.name != "nt":
        os.chmod(_bin(home) / "resolve-runtime.sh", 0o755)


def _staged_slot(home: Path, version: str = VERSION) -> Path:
    slot = home / ".copilot-extensions" / "apps" / "agent-worktrees" / "versions" / version
    site = "Lib/site-packages" if os.name == "nt" else f"lib/python3.{sys.version_info[1]}/site-packages"
    scripts = slot / ".venv" / site / "agent_worktrees" / "_runtime_assets" / "scripts"
    scripts.mkdir(parents=True)
    for name, data in NEW.items():
        (scripts / name).write_bytes(data)
    return scripts


def _current(home: Path) -> dict[str, bytes]:
    return {name: (_bin(home) / name).read_bytes() for name in OLD}


def _step(result: dict[str, Any], name: str) -> dict[str, Any]:
    return next(step for step in result["steps"] if step["step"] == name)


def test_apply_forwards_legacy_resolvers_before_the_fence(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    seen: list[dict[str, bytes]] = []

    def enumerate_processes() -> list[processes.ProcessInfo]:
        if follow.fence_active(home):
            seen.append(_current(home))
        return []

    plan = migration.plan(home, StagingSteps(home), enumerator=enumerate_processes)
    assert [entry["followAware"] for entry in plan["forwarding"]] == [False, False]

    result = run(migration.apply, home, StagingSteps(home), enumerator=enumerate_processes)

    assert result["outcome"] == "applied", result
    # Fenced callers already run the follow-aware resolver: it waits at the fence.
    assert seen and all(current == NEW for current in seen)
    assert _current(home) == NEW
    assert _step(result, "forward")["result"]["forwarded"] == list(OLD)
    folder = home / ".copilot-extensions" / "footprint-migration" / result["migrationId"]
    record = forwarding.read_record(folder)
    assert record is not None
    for entry in record["entries"]:
        assert Path(entry["backup"]).read_bytes() == OLD[entry["name"]]
    if os.name != "nt":
        assert stat.S_IMODE((_bin(home) / "resolve-runtime.sh").stat().st_mode) == 0o755
    assert "unforward" not in result
    assert forwarding.problems(home) == []


def test_follow_aware_resolvers_are_left_alone(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home, NEW)

    result = run(migration.apply, home, StagingSteps(home))

    assert result["outcome"] == "applied", result
    entries = _step(result, "forward")["result"]["entries"]
    assert [entry["status"] for entry in entries] == ["already-follow-aware"] * 2
    assert _current(home) == NEW


def test_a_profile_without_legacy_resolvers_forwards_nothing(home: Path) -> None:
    legacy_profile(home)

    result = run(migration.apply, home, StagingSteps(home))

    assert result["outcome"] == "applied", result
    assert [entry["status"] for entry in _step(result, "forward")["result"]["entries"]] == [
        "absent", "absent",
    ]
    assert not _bin(home).exists()


def test_apply_stops_before_the_fence_without_a_follow_aware_source(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    fenced: list[bool] = []

    def enumerate_processes() -> list[processes.ProcessInfo]:
        fenced.append(follow.fence_active(home))
        return []

    steps = StagingSteps(home)
    result = run(migration.apply, home, steps, enumerator=enumerate_processes)

    assert result["outcome"] == "failed", result
    assert "forwarding-source-missing" in result["error"]
    assert _current(home) == OLD
    assert not any(fenced)
    assert not (home / ".copilot-extensions" / "install-footprint").exists()
    assert "resume" in steps.calls and "switch" not in steps.calls


def test_an_installed_front_door_that_predates_the_fence_blocks_the_migration(
    home: Path,
) -> None:
    # An older front door takes a fenced resolver's empty result for a missing
    # install and provisions or falls back to a PATH interpreter mid-copy.
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    front = home / ".local" / "bin"
    front.mkdir(parents=True)
    shipped = Path(__file__).resolve().parents[2] / "plugins" / "agent-worktrees" / "bin"
    for name in ("agent-worktrees", "agent-worktrees.ps1"):
        (front / name).write_bytes((shipped / name).read_bytes())
    assert migration.plan(home, StagingSteps(home))["ready"] is True

    (front / "agent-worktrees.ps1").write_bytes(
        b"$AwPy = & resolve-runtime.ps1\r\nif (-not $AwPy) { install }\r\n")
    plan = migration.plan(home, StagingSteps(home))
    refusal = next(r for r in plan["refusals"] if r["reason"] == "front-door-not-fence-aware")
    assert refusal["paths"] == [str(front / "agent-worktrees.ps1")]
    steps = StagingSteps(home)
    result = run(migration.apply, home, steps)
    assert result["outcome"] == "refused", result
    assert _current(home) == OLD and steps.calls == ["preflight"]
    assert not follow.fence_active(home)


@pytest.mark.parametrize("name", ["agent-worktrees.sh", "agent-worktrees.cmd"])
def test_an_installed_door_variant_that_skips_the_fence_blocks_the_migration(
    home: Path, name: str,
) -> None:
    # A stray .sh (a legacy profile has none) or a .cmd that runs a slot directly
    # instead of the fence-aware .ps1 beside it would write mid-copy.
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    doors = _fence_aware_doors(home)
    assert migration.plan(home, StagingSteps(home))["ready"] is True

    (services.bin_dir(home) / name).write_bytes(GENERIC)
    plan = migration.plan(home, StagingSteps(home))
    refusal = next(r for r in plan["refusals"] if r["reason"] == "front-door-not-fence-aware")
    assert refusal["paths"] == [str(services.bin_dir(home) / name)]
    steps = StagingSteps(home)
    result = run(migration.apply, home, steps)
    assert result["outcome"] == "refused", result
    assert steps.calls == ["preflight"] and not follow.fence_active(home)

    # A fence-aware variant (or none) is accepted.
    fixed = doors["agent-worktrees"] if name.endswith(".sh") else doors[name]
    (services.bin_dir(home) / name).write_bytes(fixed)
    assert migration.plan(home, StagingSteps(home))["ready"] is True


# The app footprint's own launcher: it runs <root>/current-version's slot
# directly and never consults a resolver or the fence.
GENERIC = b"$slot = Join-Path $root (Get-Content current-version)\r\n& $slot @args\r\n"


class ActivatingSteps(StagingSteps):
    """Records the launchers and installs the app footprint's, as activation does."""

    def switch(self, context: migration.Context) -> dict[str, Any]:
        result = super().switch(context)
        if context.direction == migration.FORWARD:
            services.snapshot(self.home, ["agent-worktrees"],
                              states.migration_dir(self.home, context.migration_id) / "launchers")
            for door in services.launcher_files(self.home, ["agent-worktrees"]):
                door.unlink()
                door.write_bytes(GENERIC)
            # Activation writes every launcher variant, recorded or not.
            services.bin_dir(self.home).mkdir(parents=True, exist_ok=True)
            for name in ("agent-worktrees", "agent-worktrees.sh", "agent-worktrees.ps1",
                         "agent-worktrees.cmd"):
                (services.bin_dir(self.home) / name).unlink(missing_ok=True)
                (services.bin_dir(self.home) / name).write_bytes(GENERIC)
        return result


def _fence_aware_doors(home: Path) -> dict[str, bytes]:
    shipped = Path(__file__).resolve().parents[2] / "plugins" / "agent-worktrees" / "bin"
    doors = {
        name: (shipped / name).read_bytes()
        for name in ("agent-worktrees", "agent-worktrees.ps1", "agent-worktrees.cmd")
    }
    services.bin_dir(home).mkdir(parents=True, exist_ok=True)
    for name, data in doors.items():
        (services.bin_dir(home) / name).write_bytes(data)
    return doors


def test_an_applied_footprint_stays_rollbackable_through_its_front_doors(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    legacy = _fence_aware_doors(home)
    applied = run(migration.apply, home, ActivatingSteps(home))
    assert applied["outcome"] == "applied", applied.get("refusals", applied)
    installed = {name: (services.bin_dir(home) / name).read_bytes() for name in legacy}
    assert set(installed.values()) == {GENERIC}
    activated = services.bin_dir(home) / "agent-worktrees.sh"
    assert activated.read_bytes() == GENERIC

    plan = migration.plan(home, ActivatingSteps(home))
    assert not [r for r in plan["refusals"] if r["reason"] == "front-door-not-fence-aware"], plan

    fenced: list[dict[str, bytes]] = []

    def enumerate_processes() -> list[processes.ProcessInfo]:
        if follow.fence_active(home):
            fenced.append({name: (services.bin_dir(home) / name).read_bytes() for name in legacy})
            # An activation-only variant would bypass the fence; it is moved aside.
            assert not activated.exists()
        return []

    result = run(migration.rollback, home, ActivatingSteps(home), enumerator=enumerate_processes)

    assert result["outcome"] == "rolled-back", result
    # Every CLI call during the copy back goes through a door that waits at the fence.
    assert fenced and all(doors == legacy for doors in fenced)
    assert sorted(_step(result, "front-doors")["result"]["published"]) == sorted(legacy)
    assert _step(result, "front-doors")["result"]["removed"] == ["agent-worktrees.sh"]
    folder = home / ".copilot-extensions" / "footprint-migration" / result["migrationId"]
    record = json.loads((folder / forwarding.FRONT_DOOR_RECORD).read_text(encoding="utf-8"))
    assert {Path(entry["backup"]).read_bytes() for entry in record["entries"]} == {GENERIC}


def test_a_symlinked_front_door_rolls_back_through_its_recorded_target(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    doors = _fence_aware_doors(home)
    bin_dir = services.bin_dir(home)
    (bin_dir / "agent-worktrees.sh").write_bytes(doors["agent-worktrees"])
    (bin_dir / "agent-worktrees").unlink()
    try:
        os.symlink("agent-worktrees.sh", bin_dir / "agent-worktrees")
    except OSError:
        pytest.skip("symlinks are unavailable here")
    applied = run(migration.apply, home, ActivatingSteps(home))
    assert applied["outcome"] == "applied", applied.get("refusals", applied)
    assert (bin_dir / "agent-worktrees.sh").read_bytes() == GENERIC

    plan = migration.plan(home, ActivatingSteps(home))
    assert not [r for r in plan["refusals"] if r["reason"] == "front-door-not-fence-aware"], plan

    fenced: list[bytes] = []

    def enumerate_processes() -> list[processes.ProcessInfo]:
        if follow.fence_active(home):
            assert os.readlink(bin_dir / "agent-worktrees") == "agent-worktrees.sh"
            fenced.append((bin_dir / "agent-worktrees").read_bytes())
        return []

    result = run(migration.rollback, home, ActivatingSteps(home), enumerator=enumerate_processes)

    assert result["outcome"] == "rolled-back", result
    assert fenced and all(data == doors["agent-worktrees"] for data in fenced)
    assert _step(result, "front-doors")["result"]["removed"] == []


def test_a_rollback_moves_aside_doors_activation_added_to_a_profile_without_any(
    home: Path,
) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    applied = run(migration.apply, home, ActivatingSteps(home))
    assert applied["outcome"] == "applied", applied
    snapshot = services.read_snapshot(states.migration_dir(home, applied["migrationId"]) / "launchers")
    assert snapshot is not None and snapshot["files"] == []

    plan = migration.plan(home, ActivatingSteps(home))
    assert not [r for r in plan["refusals"] if r["reason"] == "front-door-not-fence-aware"], plan

    activated = sorted(path.name for path in services.bin_dir(home).iterdir())
    seen: list[list[str]] = []

    def enumerate_processes() -> list[processes.ProcessInfo]:
        if follow.fence_active(home):
            seen.append(sorted(path.name for path in services.bin_dir(home).iterdir()))
        return []

    result = run(migration.rollback, home, ActivatingSteps(home), enumerator=enumerate_processes)

    assert result["outcome"] == "rolled-back", result
    assert seen and all(names == [] for names in seen)
    assert sorted(_step(result, "front-doors")["result"]["removed"]) == activated


def _new_side_holder(home: Path) -> processes.ProcessInfo:
    exe = home / ".copilot-extensions" / "apps" / "agent-dispatch" / "versions" / "0.1.0"
    return processes.ProcessInfo(pid=4242, parent=1, exe=str(exe / "python.exe"),
                                 cmdline="python.exe -m agent_dispatch")


@pytest.mark.parametrize("recorded", [False, True], ids=["empty-snapshot", "recorded-doors"])
def test_a_rollback_stopped_before_the_switch_gives_the_app_footprint_its_doors_back(
    home: Path, recorded: bool,
) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    if recorded:
        _fence_aware_doors(home)
    applied = run(migration.apply, home, ActivatingSteps(home))
    assert applied["outcome"] == "applied", applied
    bin_dir = services.bin_dir(home)
    installed = {path.name: path.read_bytes() for path in bin_dir.iterdir()}
    assert installed and set(installed.values()) == {GENERIC}
    at_resume: list[dict[str, bytes]] = []

    class Resuming(ActivatingSteps):
        def resume(self, context: migration.Context) -> dict[str, Any]:
            at_resume.append({path.name: path.read_bytes() for path in bin_dir.iterdir()})
            return super().resume(context)

    result = run(migration.rollback, home, Resuming(home),
                 enumerator=lambda: [_new_side_holder(home)])

    assert result["outcome"] == "stopped-before-copy", result
    assert selector(home) == "new\n"
    published = _step(result, "front-doors")["result"]
    assert published["published" if recorded else "removed"], published
    # The selected footprint is reachable through its own launchers again before
    # its services resume.
    assert at_resume == [installed]
    assert {path.name: path.read_bytes() for path in bin_dir.iterdir()} == installed
    assert sorted(result["frontDoors"]["restored"]) == sorted(installed)
    assert "frontDoorsError" not in result


def test_a_rollback_refuses_while_the_recorded_front_doors_ignore_the_fence(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    _fence_aware_doors(home)
    applied = run(migration.apply, home, ActivatingSteps(home))
    assert applied["outcome"] == "applied", applied
    # The recorded legacy .ps1 predates the fence.
    folder = states.migration_dir(home, applied["migrationId"]) / "launchers"
    record = services.read_snapshot(folder)
    assert record is not None
    stale = b"$AwPy = & resolve-runtime.ps1\r\nif (-not $AwPy) { install }\r\n"
    digest = hashlib.sha256(stale).hexdigest()
    (folder / "blobs" / digest).write_bytes(stale)
    for row in record["files"]:
        if row["name"] == "agent-worktrees.ps1":
            row["sha256"] = digest
    (folder / "launchers.json").write_text(json.dumps(record), encoding="utf-8")

    plan = migration.plan(home, ActivatingSteps(home))
    refusal = next(r for r in plan["refusals"] if r["reason"] == "front-door-not-fence-aware")
    assert [Path(path).name for path in refusal["paths"]] == ["agent-worktrees.ps1"]
    result = run(migration.rollback, home, ActivatingSteps(home))
    assert result["outcome"] == "refused", result
    assert selector(home) == "new\n"


class OtherAppSteps(StagingSteps):
    """An activation that recorded and replaced only another app's launchers."""

    def switch(self, context: migration.Context) -> dict[str, Any]:
        result = super().switch(context)
        if context.direction == migration.FORWARD:
            services.snapshot(self.home, ["agent-dispatch"],
                              states.migration_dir(self.home, context.migration_id) / "launchers")
        return result


@pytest.mark.parametrize("fence_aware", [True, False], ids=["fence-aware", "stale"])
def test_a_snapshot_without_agent_worktrees_leaves_its_installed_doors_to_validation(
    home: Path, fence_aware: bool,
) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    doors = _fence_aware_doors(home)
    applied = run(migration.apply, home, OtherAppSteps(home))
    assert applied["outcome"] == "applied", applied
    snapshot = services.read_snapshot(states.migration_dir(home, applied["migrationId"]) / "launchers")
    assert snapshot is not None and snapshot["commands"] == ["agent-dispatch"]
    bin_dir = services.bin_dir(home)
    if not fence_aware:
        doors["agent-worktrees.ps1"] = b"$AwPy = & resolve-runtime.ps1\r\nif (-not $AwPy) { install }\r\n"
        (bin_dir / "agent-worktrees.ps1").write_bytes(doors["agent-worktrees.ps1"])

    plan = migration.plan(home, OtherAppSteps(home))
    refusals = [r for r in plan["refusals"] if r["reason"] == "front-door-not-fence-aware"]
    if not fence_aware:
        # The installed door is what the copy window runs, so it is still checked.
        assert [Path(path).name for path in refusals[0]["paths"]] == ["agent-worktrees.ps1"]
        return
    assert not refusals, plan

    result = run(migration.rollback, home, OtherAppSteps(home))

    assert result["outcome"] == "rolled-back", result
    # Activation never replaced these doors, so the rollback neither republishes
    # nor moves them aside.
    assert _step(result, "front-doors")["result"] == {"published": [], "removed": []}
    assert {name: (bin_dir / name).read_bytes() for name in doors} == doors


def test_a_reverted_switch_restores_the_original_resolvers(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    steps = StagingSteps(home, problems=({"reason": "launcher-missing"},))

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert selector(home) == "legacy\n"
    assert _current(home) == OLD
    assert [entry["status"] for entry in result["unforward"]] == ["restored"] * 2


def test_a_drain_stop_restores_the_original_resolvers(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    holder = processes.ProcessInfo(
        pid=4242, parent=1,
        exe=str(home / ".agent-dispatch" / "versions" / "0.1.0" / "python.exe"),
        cmdline="python.exe -m agent_dispatch",
    )

    result = run(migration.apply, home, StagingSteps(home), enumerator=lambda: [holder])

    assert result["outcome"] == "stopped-before-copy", result
    assert _current(home) == OLD


def test_a_kept_switch_keeps_forwarding(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    steps = StagingSteps(
        home, problems=({"reason": "launcher-missing"},),
        unswitch_error=RuntimeError("service would not stop"),
    )

    result = run(migration.apply, home, steps)

    assert result["outcome"] == "failed", result
    assert selector(home) == "new\n"
    assert _current(home) == NEW
    assert "unforward" not in result


def test_a_kept_failed_switch_stays_rollbackable_through_its_front_doors(home: Path) -> None:
    # Activation published app-footprint doors, then undo failed: the kept
    # footprint must still plan its way back to the recorded legacy doors.
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    _fence_aware_doors(home)
    steps = ActivatingSteps(
        home, problems=({"reason": "launcher-missing"},),
        unswitch_error=RuntimeError("incoming writers still running after their stop: 1"),
    )

    kept = run(migration.apply, home, steps)

    assert kept["outcome"] == "failed", kept.get("refusals", kept)
    assert selector(home) == "new\n"
    assert (services.bin_dir(home) / "agent-worktrees.ps1").read_bytes() == GENERIC
    plan = migration.plan(home, ActivatingSteps(home))
    assert plan["direction"] == "new-to-legacy"
    assert plan["refusals"] == [], plan


def test_verify_fails_while_a_legacy_resolver_ignores_the_move(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)

    def rewrite() -> None:
        # An installer republishes a resolver that predates follow-the-move.
        (_bin(home) / "resolve-runtime.sh").write_bytes(OLD["resolve-runtime.sh"])

    result = run(migration.apply, home, StagingSteps(home, on_switch=rewrite))

    assert result["outcome"] == "failed", result
    assert "legacy-entry-not-forwarded" in result["error"]
    assert selector(home) == "legacy\n"
    statuses = {entry["name"]: entry["status"] for entry in result["unforward"]}
    assert statuses == {"resolve-runtime.ps1": "restored", "resolve-runtime.sh": "original"}


def test_rollback_restores_the_original_resolvers(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    assert run(migration.apply, home, StagingSteps(home))["outcome"] == "applied"

    result = run(migration.rollback, home, StagingSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert selector(home) == "legacy\n"
    assert _current(home) == OLD
    assert [entry["status"] for entry in result["unforward"]] == ["restored"] * 2


def test_rollback_never_overwrites_a_resolver_changed_since_forwarding(home: Path) -> None:
    legacy_profile(home)
    _legacy_resolvers(home)
    _staged_slot(home)
    assert run(migration.apply, home, StagingSteps(home))["outcome"] == "applied"
    update = b"# footprint-follow: 1\r\n# newer installer\r\n"
    (_bin(home) / "resolve-runtime.ps1").write_bytes(update)

    result = run(migration.rollback, home, StagingSteps(home))

    assert result["outcome"] == "rolled-back", result
    assert (_bin(home) / "resolve-runtime.ps1").read_bytes() == update
    assert (_bin(home) / "resolve-runtime.sh").read_bytes() == OLD["resolve-runtime.sh"]
    statuses = {entry["name"]: entry["status"] for entry in result["unforward"]}
    assert statuses == {
        "resolve-runtime.ps1": "changed-since-forwarded", "resolve-runtime.sh": "restored",
    }


def test_rollback_forwards_a_resolver_an_installer_downgraded(home: Path) -> None:
    legacy_profile(home)
    _staged_slot(home)
    assert run(migration.apply, home, StagingSteps(home))["outcome"] == "applied"
    (home / ".copilot-extensions" / "apps" / "agent-worktrees" / "current-version").write_text(
        VERSION + "\n", encoding="utf-8",
    )
    _legacy_resolvers(home)
    fenced: list[dict[str, bytes]] = []

    def enumerate_processes() -> list[processes.ProcessInfo]:
        if follow.fence_active(home):
            fenced.append(_current(home))
        return []

    result = run(migration.rollback, home, StagingSteps(home), enumerator=enumerate_processes)

    assert result["outcome"] == "rolled-back", result
    assert fenced and all(current == NEW for current in fenced)
    assert _current(home) == OLD


def test_restore_reports_a_tampered_backup_and_keeps_going(home: Path, tmp_path: Path) -> None:
    _legacy_resolvers(home)
    _staged_slot(home)
    folder = tmp_path / "migration"
    forwarding.forward(home, folder, VERSION)
    record = json.loads((folder / forwarding.RECORD).read_text(encoding="utf-8"))
    Path(record["entries"][0]["backup"]).write_bytes(b"tampered\n")

    statuses = [entry["status"] for entry in forwarding.restore([folder])]

    assert statuses == ["backup-changed", "restored"]
    assert (_bin(home) / "resolve-runtime.ps1").read_bytes() == NEW["resolve-runtime.ps1"]
    assert (_bin(home) / "resolve-runtime.sh").read_bytes() == OLD["resolve-runtime.sh"]
