"""Follow-the-move: pinned roots of the unselected footprint resolve to the selected one."""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from _footprint_migration_fixtures import isolate_home, legacy_profile, write
from worktree_manager import agent_plugin_runtime, engine_client, footprint_follow as follow, source_config
from worktree_manager import footprint_migration_processes as processes
from worktree_manager import footprint_migration_state as state


def test_follow_imports_only_the_standard_library() -> None:
    # Hooks and the runtime-admission toolkit (via source_config) load this
    # module; a repository import here pulls Manager adapters into that closure.
    tree = ast.parse(Path(follow.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names
    } | {
        "." * node.level + (node.module or "")
        for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    }
    assert {
        name for name in imported
        if name.startswith(".") or name.split(".")[0] not in sys.stdlib_module_names
    } == set()


def _publish(home: Path, selector: str) -> None:
    roots = [root.report() for root in state.build_map(home).roots]
    follow.write_selected(
        home, migration_id="m-1", direction="forward" if selector == "new" else "backward",
        selector=selector, roots=roots,
    )
    write(home / ".copilot-extensions" / "install-footprint", f"{selector}\n")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = isolate_home(tmp_path, monkeypatch)
    legacy_profile(root)
    return root


def test_the_selector_alone_decides_which_side_follows(home: Path) -> None:
    legacy = home / ".agent-dispatch"
    new = home / ".copilot-extensions/apps/agent-dispatch"
    selector = home / ".copilot-extensions" / "install-footprint"
    assert follow.follow_root(legacy, home) == legacy
    roots = [root.report() for root in state.build_map(home).roots]
    follow.write_selected(home, migration_id="m-1", direction="forward", selector="new",
                          roots=roots)
    # Published before the selector commits: legacy stays selected and in place.
    assert follow.follow_root(legacy, home) == legacy
    assert follow.follow_root(new, home) == legacy
    write(selector, "new\n")
    assert follow.follow_root(legacy, home) == new
    assert follow.follow_root(new, home) == new
    # A rollback commits the selector last; the same record then maps back.
    write(selector, "legacy\n")
    assert follow.follow_root(new, home) == legacy
    write(selector, "newer\n")
    assert follow.mapping(home) == []
    write(selector, "new\n")
    (follow.folder(home) / "selected.json").unlink()
    assert follow.mapping(home) == []


def test_forward_maps_roots_and_state_but_never_code(home: Path) -> None:
    _publish(home, "new")
    suite = home / ".copilot-extensions"
    worktrees = home / ".agent-worktrees"
    assert follow.follow_root(worktrees, home) == suite / "apps/agent-worktrees"
    assert follow.follow_root(worktrees / "repos.yaml", home) == suite / "registry/repos.yaml"
    assert follow.follow_root(worktrees / "worktrees-current.sqlite3", home) == (
        suite / "apps/agent-worktrees/state/worktrees-current.sqlite3")
    assert follow.follow_root(worktrees / "sessions/one.json", home) == (
        suite / "apps/agent-worktrees/sessions/one.json")
    assert follow.follow_root(home / ".demo/worktrees/abc.json", home) == (
        suite / "repos/demo/worktrees/abc.json")
    slot = worktrees / "versions/0.1.0/.venv/Scripts/python.exe"
    assert follow.follow_root(slot, home) == slot
    assert follow.unselected(slot, home)
    assert follow.selected_root(slot, home) == suite / "apps/agent-worktrees"
    resolver = worktrees / "resolve-runtime.ps1"
    assert follow.follow_root(resolver, home) == resolver
    # Machine-global files stay in place and are not the unselected footprint's.
    accounts = worktrees / "accounts.yaml"
    assert follow.follow_root(accounts, home) == accounts
    assert not follow.unselected(accounts, home)
    # SSH carriers and unrelated paths never follow.
    assert follow.follow_root(home / ".agent-ssh/config.json", home) == home / ".agent-ssh/config.json"
    assert not follow.unselected(home / "elsewhere", home)


def test_suite_root_project_keeps_suite_owned_names(home: Path) -> None:
    suite = home / ".copilot-extensions"
    write(home / ".agent-worktrees" / "projects.yaml",
          "projects:\n  copilot-extensions:\n    config_dir: ~/.copilot-extensions\n")
    write(suite / "config.yaml", "project: copilot-extensions\n")
    write(suite / "worktrees" / "x.yaml", "id: x\n")
    _publish(home, "new")
    assert follow.follow_root(suite, home) == suite
    assert follow.follow_root(suite / "worktrees/x.yaml", home) == (
        suite / "repos/copilot-extensions/worktrees/x.yaml")
    new_slot = suite / "apps/agent-worktrees/versions/0.2.0/python.exe"
    assert not follow.unselected(new_slot, home)
    assert follow.follow_root(new_slot, home) == new_slot


def test_backward_maps_new_roots_to_legacy(home: Path) -> None:
    _publish(home, "legacy")
    suite = home / ".copilot-extensions"
    assert follow.follow_root(suite / "apps/agent-worktrees", home) == home / ".agent-worktrees"
    assert follow.follow_root(suite / "registry/repos.yaml", home) == (
        home / ".agent-worktrees/repos.yaml")
    assert follow.follow_root(suite / "apps/agent-worktrees/state/worktrees-current.sqlite3",
                              home) == home / ".agent-worktrees/worktrees-current.sqlite3"
    assert follow.follow_root(suite / "repos/demo", home) == home / ".demo"
    new_slot = suite / "apps/agent-worktrees/versions/0.2.0/python.exe"
    assert follow.selected_root(new_slot, home) == home / ".agent-worktrees"
    assert follow.follow_root(home / ".agent-worktrees", home) == home / ".agent-worktrees"


def test_default_root_follows_an_inherited_manager_root(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy = home / ".worktree-manager"
    monkeypatch.setenv("WORKTREE_MANAGER_ROOT", str(legacy))
    assert source_config.default_root() == legacy
    _publish(home, "new")
    assert source_config.default_root() == home / ".copilot-extensions/apps/worktree-manager"
    assert source_config.default_root(follow=False) == legacy


def test_inherited_engine_argv_follows_to_the_selected_runtime(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy = [str(home / ".agent-worktrees/versions/0.1.0/.venv/Scripts/python.exe"),
              "-B", "-m", "agent_worktrees", "--project", "demo"]
    selected = ["new-python", "-m", "agent_worktrees"]
    roots: list[Path] = []

    def resolve(root: Path, module: str) -> list[str] | None:
        roots.append(root)
        return selected if root.name == "agent-worktrees" and "apps" in root.parts else None

    monkeypatch.setattr(agent_plugin_runtime, "resolve_root_command", resolve)
    monkeypatch.setattr(engine_client, "_INHERITED_ENGINE_COMMAND", None)
    monkeypatch.setenv(engine_client.ENGINE_ARGV_ENV, json.dumps(legacy))
    assert engine_client._engine_argv_override() == legacy
    _publish(home, "new")
    followed = [*selected, "--project", "demo"]
    assert engine_client._engine_argv_override() == followed
    assert roots == [home / ".copilot-extensions/apps/agent-worktrees"]
    assert engine_client.accept_inherited_engine_command() is None
    assert engine_client._INHERITED_ENGINE_COMMAND == followed
    # A selected footprint without a complete runtime refuses instead of running legacy.
    monkeypatch.setattr(agent_plugin_runtime, "resolve_root_command",
                        lambda root, module: None)
    monkeypatch.setenv(engine_client.ENGINE_ARGV_ENV, json.dumps(legacy))
    with pytest.raises(engine_client.EngineError, match="no longer selected"):
        engine_client._engine_argv_override()
    warning = engine_client.accept_inherited_engine_command()
    assert warning is not None and "restart this session" in warning
    assert engine_client._INHERITED_ENGINE_COMMAND is None


def test_fence_lifecycle(home: Path) -> None:
    assert not follow.fence_active(home)
    assert follow.wait_for_fence(home, timeout=0)
    follow.raise_fence(home, "m-1", 30)
    assert follow.fence_active(home)
    assert not follow.wait_for_fence(home, timeout=0, interval=0)
    assert not (follow.folder(home) / "fence-waiters").exists() or not os.listdir(
        follow.folder(home) / "fence-waiters")
    assert not follow.lower_fence(home, "other")
    assert follow.fence_active(home, now=time.time() + 3600) is False
    assert follow.lower_fence(home, "m-1")
    assert not follow.fence_active(home)


def test_fence_never_holds_its_own_migration(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    follow.raise_fence(home, "m-1", 30)
    monkeypatch.setenv(follow.FENCE_OWNER_ENV, "m-other")
    assert not follow.wait_for_fence(home, timeout=0, interval=0)
    monkeypatch.setenv(follow.FENCE_OWNER_ENV, "m-1")
    assert follow.fence_active(home)
    assert follow.wait_for_fence(home, timeout=0, interval=0)


def test_fence_of_an_exited_owner_is_inactive(home: Path) -> None:
    child = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                           capture_output=True, text=True, check=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    pid = int(child.stdout)
    write(follow.folder(home) / "fence", f"{pid} {int(time.time()) + 600} m-1\n")
    assert not follow.fence_active(home)


def test_waiters_are_registered_while_waiting(home: Path) -> None:
    follow.raise_fence(home, "m-1", 30)
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from worktree_manager import footprint_follow as f\n"
        "sys.exit(0 if f.wait_for_fence(Path(sys.argv[1]), timeout=20, interval=0.05) else 3)\n"
    )
    waiter = subprocess.Popen(
        [getattr(sys, "_base_executable", None) or sys.executable, "-c", script, str(home)],
        env={**os.environ}, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.monotonic() + 20
        while waiter.pid not in follow.waiters(home):
            assert time.monotonic() < deadline, "the waiter never registered"
            time.sleep(0.05)
        # Bound to this fence and to the waiting process's own incarnation.
        assert follow.waiters(home, "m-1") == {waiter.pid: follow.started_token(waiter.pid)}
        assert follow.started_token(waiter.pid) != "-"
        # The census excuses a waiter only when its recorded start matches.
        assert follow.started_token(waiter.pid) == str(processes.start_ticks(waiter.pid))
        assert follow.waiters(home, "m-0") == {}
        follow.lower_fence(home, "m-1")
        assert waiter.wait(timeout=30) == 0
    finally:
        if waiter.poll() is None:
            waiter.terminate()
            waiter.wait(timeout=30)
    assert follow.waiters(home) == {}


def test_leaked_waiter_registrations_are_cleared(home: Path) -> None:
    waiting = follow.folder(home) / "fence-waiters"
    write(waiting / "424242", "")
    follow.raise_fence(home, "m-1", 30)
    assert follow.waiters(home) == {}
    write(waiting / "424243", "")
    assert follow.lower_fence(home, "m-1")
    assert follow.waiters(home) == {}
    assert not waiting.exists()


def test_selected_record_format_is_pinned_for_shell_readers(home: Path) -> None:
    # resolve-runtime.sh reads selected.json line-wise (no JSON parser in POSIX
    # sh); its patterns depend on this exact indent=2 layout and key spelling.
    import re

    _publish(home, "new")
    record = (follow.folder(home) / "selected.json").read_text(encoding="utf-8")
    lines = record.splitlines()
    assert re.fullmatch(r'  "schema": "copilot-extensions\.footprint-follow",', lines[1])
    assert any(re.fullmatch(r'  "selector": "new",?', line) for line in lines)
    assert record.endswith("}\n") and "\r" not in record
    scripts = Path(__file__).resolve().parents[2] / "plugins" / "agent-worktrees" / "scripts"
    shell = (scripts / "resolve-runtime.sh").read_text(encoding="utf-8")
    assert '''^  "schema": "copilot-extensions.footprint-follow",$''' in shell
    # The direction comes from the selector file, never the record's own field.
    assert '"selector"' not in shell


def test_waiter_markers_bind_the_fence_and_the_process_start(home: Path) -> None:
    waiting = follow.folder(home) / "fence-waiters"
    for name, text in [("11", "m-1 100\n"), ("12", "m-0 100\n"), ("13", ""), ("14", "m-1\n"),
                       ("15", "m-1 100 extra\n"), ("x", "m-1 100\n")]:
        write(waiting / name, text)
    assert follow.waiters(home, "m-1") == {11: "100"}
    # Unbound, every numbered marker is listed; a malformed one records no start.
    assert follow.waiters(home) == {11: "100", 12: "100", 13: "-", 14: "-", 15: "-"}


def test_extend_fence_keeps_only_its_own_fence_and_its_waiters(home: Path) -> None:
    follow.raise_fence(home, "m-1", 1)
    first = follow.read_fence(home)
    assert first is not None
    write(follow.folder(home) / "fence-waiters" / "11", "m-1 100\n")
    assert not follow.extend_fence(home, "m-0", 600)
    assert follow.read_fence(home) == first
    assert follow.extend_fence(home, "m-1", 600)
    extended = follow.read_fence(home)
    assert extended is not None and extended["expiresAt"] > first["expiresAt"] + 500
    assert (extended["pid"], extended["migrationId"]) == (first["pid"], "m-1")
    assert follow.waiters(home, "m-1") == {11: "100"}
    # Extending never shortens the fence.
    assert follow.extend_fence(home, "m-1", 1)
    assert follow.read_fence(home) == extended
