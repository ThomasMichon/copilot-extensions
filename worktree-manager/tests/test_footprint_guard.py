"""The stale-footprint guard refuses a Manager whose environment pins the footprint a migration left."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

from _footprint_migration_fixtures import FakeSteps, isolate_home, legacy_profile, run, write
from worktree_manager import __main__ as manager_main
from worktree_manager import footprint_guard as guard
from worktree_manager import footprint_migration as migration


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = isolate_home(tmp_path, monkeypatch)
    monkeypatch.delenv(guard.OVERRIDE, raising=False)
    return home


def legacy_root(home: Path) -> Path:
    return home / ".worktree-manager"


def new_root(home: Path) -> Path:
    return home / ".copilot-extensions" / "apps" / "worktree-manager"


def environ(home: Path, root: Path, **extra: str) -> dict[str, str]:
    return {"HOME": str(home), "USERPROFILE": str(home), "WORKTREE_MANAGER_ROOT": str(root), **extra}


def select(home: Path, selector: str, direction: str | None) -> None:
    write(home / ".copilot-extensions" / "install-footprint", f"{selector}\n")
    if direction is not None:
        write(home / ".copilot-extensions" / "footprint-migration" / guard.SELECTED_FILE, json.dumps({
            "migrationId": "m-1", "direction": direction, "selector": selector, "state": "applied",
        }))


def test_a_completed_migration_refuses_writers_of_the_footprint_it_left(home: Path) -> None:
    legacy_profile(home)
    assert run(migration.apply, home, FakeSteps(home))["outcome"] == "applied"

    reason = guard.refusal(["list"], environ(home, legacy_root(home)))

    assert reason is not None
    assert "restart this session; state moved to the new footprint" in reason
    assert "install-footprint=new" in reason and guard.OVERRIDE in reason
    assert guard.refusal(["list"], environ(home, new_root(home))) is None

    assert run(migration.rollback, home, FakeSteps(home))["outcome"] == "rolled-back"

    # The mirror: a session started on the new footprint must restart after a rollback.
    reason = guard.refusal(["list"], environ(home, new_root(home)))
    assert reason is not None and "state moved to the legacy footprint" in reason
    assert guard.refusal(["list"], environ(home, legacy_root(home))) is None


@pytest.mark.parametrize(("selector", "direction"), [
    ("new", None),  # selected by hand, e.g. a fresh install: no migration moved state
    ("new", "new-to-legacy"),  # the marker disagrees with the selector
    ("legacy", "legacy-to-new"),
])
def test_without_a_matching_completed_migration_nothing_refuses(
    home: Path, selector: str, direction: str | None,
) -> None:
    select(home, selector, direction)

    assert guard.refusal(["list"], environ(home, legacy_root(home))) is None


@pytest.mark.parametrize("case", ["override", "maintenance", "footprint", "doctor", "elsewhere"])
def test_exempt_callers_are_never_refused(home: Path, case: str) -> None:
    select(home, "new", "legacy-to-new")
    env = environ(home, legacy_root(home))
    args = ["list"]
    if case == "override":
        env[guard.OVERRIDE] = "1"
    elif case == "maintenance":
        # The migration itself runs while maintenance is held.
        write(home / ".copilot-extensions" / "maintenance", "token\n")
    elif case == "elsewhere":
        env["WORKTREE_MANAGER_ROOT"] = str(home / "dev-root")
    else:
        args = [case, "migrate", "--status"]

    assert guard.refusal(args, env) is None


def test_a_slot_interpreter_names_its_footprint_without_a_pinned_root(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    select(home, "new", "legacy-to-new")
    env = {"HOME": str(home), "USERPROFILE": str(home)}

    monkeypatch.setattr(sys, "prefix", str(legacy_root(home) / "versions" / "1.0"))
    assert guard.refusal(["list"], env) is not None
    monkeypatch.setattr(sys, "prefix", str(new_root(home) / "versions" / "1.0" / ".venv"))
    assert guard.refusal(["list"], env) is None
    # A source checkout's interpreter pins no footprint.
    monkeypatch.setattr(sys, "prefix", str(home / "src" / ".venv"))
    assert guard.refusal(["list"], env) is None


def test_an_unreadable_selector_is_never_guessed(home: Path) -> None:
    select(home, "new", "legacy-to-new")
    write(home / ".copilot-extensions" / "install-footprint", "sideways\n")

    assert guard.refusal(["list"], environ(home, legacy_root(home))) is None


def test_the_manager_entry_point_exits_with_the_restart_message(
    home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    select(home, "new", "legacy-to-new")
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(legacy_root(home)))

    assert manager_main.main(["projects", "list"]) == guard.EXIT_STALE
    assert "restart this session; state moved to the new footprint" in capsys.readouterr().err
