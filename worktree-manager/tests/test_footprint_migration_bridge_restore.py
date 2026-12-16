"""Regression tests ensuring footprint migrate restores agent-bridge on completion and resume."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import cast

from worktree_manager import footprint_migration as migration
from worktree_manager import footprint_migration_services as services
from worktree_manager.footprint_migration_processes import ProcessInfo

from _footprint_migration_fixtures import run
from test_footprint_migration_receivers import (
    FakeFootprints,
    World,
    dispatch_profile,
    home as home,
    install_launcher,
)


def test_footprint_migrate_restores_agent_bridge_on_switch_and_resume(
    home: Path, tmp_path: Path,
) -> None:
    """When agent-bridge is part of the footprint, switch() starts it and aborted/resumed migrations restore it."""
    dispatch_profile(home)
    write_cfg = home / ".agent-bridge" / "current-version"
    write_cfg.parent.mkdir(parents=True, exist_ok=True)
    write_cfg.write_text("0.22.0\n", encoding="utf-8")
    install_launcher(home, "agent-bridge", "legacy agent-bridge\n")

    # 1. Quiesce still classifies a running bridge daemon as an operator step (never force-killed).
    bridge_proc = ProcessInfo(
        9999, 1, "python.exe",
        '"python.exe" -B -c "import runpy;runpy.run_module(\'agent_bridge\')" start',
    )
    assert services.service_for(bridge_proc) is None
    classified = services.classify(bridge_proc)
    assert classified["class"] == "bridge-daemon"
    assert "restores agent-bridge" in classified["advice"]

    # 2. Forward apply with agent-bridge in the footprint restores agent-bridge (`service start`) on switch!
    world = World(home)
    world.start("agent-dispatch", "legacy")
    apps = {
        "agent-dispatch": ("0.2.0", ("agent-dispatch",)),
        "agent-bridge": ("0.22.0", ("agent-bridge",)),
    }
    footprints = FakeFootprints(home, apps)
    applied = run(migration.apply, home, world.steps(footprints), enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    switched = next(step["result"] for step in applied["steps"] if step["step"] == "switch")
    assert "agent-bridge" in switched["started"]
    bridge_verbs = [(verb, side) for app, verb, side in world.verbs if app == "agent-bridge"]
    assert (("service", "start"), "new") in bridge_verbs

    # 3. Direct resume() on a clean outgoing home also restores agent-bridge (`service start`)!
    home2 = tmp_path / "home-resume"
    home2.mkdir()
    dispatch_profile(home2)
    install_launcher(home2, "agent-bridge", "legacy agent-bridge\n")
    world2 = World(home2)
    steps2 = world2.steps(FakeFootprints(home2, apps))
    steps2.stopped = ["agent-dispatch"]
    context = cast("migration.Context", SimpleNamespace(
        home=home2, migration_id="m-resume", direction=migration.FORWARD,
        manager_daemons=[], restart_options={},
    ))
    resumed = steps2.resume(context)
    assert "agent-bridge" in resumed["started"]
    bridge_resume_verbs = [(verb, side) for app, verb, side in world2.verbs if app == "agent-bridge"]
    assert (("service", "start"), "legacy") in bridge_resume_verbs
