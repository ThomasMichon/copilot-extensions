"""Regression tests ensuring footprint migrate restores agent-bridge on completion and resume."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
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

    # 2. Forward apply restores agent-bridge AFTER maintenance releases and verifies readiness.
    world = World(home)
    world.start("agent-dispatch", "legacy")
    apps = {
        "agent-dispatch": ("0.2.0", ("agent-dispatch",)),
        "agent-bridge": ("0.22.0", ("agent-bridge",)),
    }
    observed_envs: list[tuple[tuple[str, ...], dict[str, str], str]] = []
    footprints = FakeFootprints(home, apps)
    steps = world.steps(footprints)
    orig_runner = steps.runner

    def _recording_run(argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path) -> int:
        if any("agent-bridge" in part for part in argv):
            notice_path = home / ".copilot-extensions" / "maintenance.json"
            status = json.loads(notice_path.read_text(encoding="utf-8")).get("status", "") if notice_path.exists() else "absent"
            verb = ("installer-readiness",) if argv[-1] == "installer-readiness" else tuple(argv[-2:])
            observed_envs.append((verb, dict(env), str(status)))
        return orig_runner(argv, env, timeout, log)

    steps.runner = _recording_run
    applied = run(migration.apply, home, steps, enumerator=world.enumerate)

    assert applied["outcome"] == "applied", applied
    restored = next(step["result"] for step in applied["steps"] if step["step"] == "restore-deferred")
    assert restored["started"] == ["agent-bridge"]
    assert restored["failures"] == []
    bridge_verbs = [(verb, side) for app, verb, side in world.verbs if app == "agent-bridge"]
    assert (("service", "start"), "new") in bridge_verbs
    assert (("installer-readiness",), "new") in bridge_verbs
    # Maintenance notice is already released ('complete') when agent-bridge starts (compatible with older gates).
    assert observed_envs and all(status == "complete" for _v, _e, status in observed_envs)
    readiness_envs = [env for verb, env, _s in observed_envs if verb == ("installer-readiness",)]
    assert readiness_envs and readiness_envs[0].get("AGENT_BRIDGE_NO_ENSURE") == "1"

    # 3. Reachable-but-unready daemon (service start exits 0, installer-readiness exits 1) fails outcome & summary without undoing switch.
    home2 = tmp_path / "home-unready"
    home2.mkdir()
    dispatch_profile(home2)
    install_launcher(home2, "agent-bridge", "legacy agent-bridge\n")
    world2 = World(home2)
    world2.start("agent-dispatch", "legacy")
    steps2 = world2.steps(FakeFootprints(home2, apps))
    orig_runner2 = steps2.runner

    def _unready_run(argv: Sequence[str], env: Mapping[str, str], timeout: float, log: Path) -> int:
        if any("agent-bridge" in part for part in argv) and argv[-1] == "installer-readiness":
            return 1
        return orig_runner2(argv, env, timeout, log)

    steps2.runner = _unready_run
    failed_restore = run(migration.apply, home2, steps2, enumerator=world2.enumerate)
    assert failed_restore["outcome"] == "failed", failed_restore
    assert "readiness check exited 1" in failed_restore.get("restoreError", "")
    assert migration.read_selector(home2) == "new"
    from worktree_manager import footprint_migration_detach as detach

    summary = detach.summarize(failed_restore, selector="new")
    assert "agent-bridge" not in summary["started"]
    assert any("deferred service restoration failed" in line for line in summary["advice"])

    # 4. Refused migration (already on target selector) never runs deferred restoration.
    refused_world = World(home)
    refused_steps = refused_world.steps(FakeFootprints(home, apps))
    refused = run(migration.apply, home, refused_steps, enumerator=refused_world.enumerate)
    assert refused["outcome"] == "refused", refused
    assert not any(app == "agent-bridge" for app, _verb, _side in refused_world.verbs)

    # 5. Failed-keep unqualified incoming footprint leaves deferred Bridge stopped.
    unqual_steps = world2.steps(FakeFootprints(home2, apps))
    unqual_steps._incoming_start_blocked = True
    ctx = cast("migration.Context", SimpleNamespace(
        home=home2, migration_id="m-unqual", direction=migration.FORWARD,
        manager_daemons=[], restart_options={},
    ))
    blocked = unqual_steps.restore_deferred(ctx, outgoing=False)
    assert blocked["started"] == [] and blocked["failures"] == []
