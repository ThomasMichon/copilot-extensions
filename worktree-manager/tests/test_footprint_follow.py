"""Follow-the-move: pinned roots of the unselected footprint resolve to the selected one."""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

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
    lease = suite / "footprint-writers" / "4400.7"
    write(lease, "")
    _publish(home, "new")
    assert follow.follow_root(suite, home) == suite
    assert follow.follow_root(suite / "worktrees/x.yaml", home) == (
        suite / "repos/copilot-extensions/worktrees/x.yaml")
    # Writer leases are the suite's own: never project state to copy.
    assert follow.follow_root(lease, home) == lease
    project = next(root for root in state.build_map(home).roots if root.legacy == suite)
    assert not project.forward(("footprint-writers", "4400.7"))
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
    monkeypatch.setattr(engine_client, "_INHERITED_ENGINE_ERROR", None)
    monkeypatch.setattr(engine_client, "_ENGINE_CMD_OVERRIDE", None)
    monkeypatch.delenv(engine_client.ENGINE_CMD_ENV, raising=False)
    monkeypatch.setenv(engine_client.ENGINE_ARGV_ENV, json.dumps(legacy))
    assert engine_client._engine_argv_override() == legacy
    _publish(home, "new")
    followed = [*selected, "--project", "demo"]
    assert engine_client._engine_argv_override() == followed
    assert roots == [home / ".copilot-extensions/apps/agent-worktrees"]
    assert engine_client.accept_inherited_engine_command() is None
    assert engine_client._INHERITED_ENGINE_COMMAND == followed
    assert engine_client.engine_base_command() == followed
    # A selected footprint without a complete runtime refuses instead of running legacy.
    monkeypatch.setattr(agent_plugin_runtime, "resolve_root_command",
                        lambda root, module: None)
    monkeypatch.setenv(engine_client.ENGINE_ARGV_ENV, json.dumps(legacy))
    with pytest.raises(engine_client.EngineError, match="no longer selected"):
        engine_client._engine_argv_override()
    warning = engine_client.accept_inherited_engine_command()
    assert warning is not None and "restart this session" in warning
    assert engine_client._INHERITED_ENGINE_COMMAND is None
    # Accepted once, the refusal stands: engine operations never fall back to the
    # unselected installation.
    monkeypatch.setattr(engine_client, "installed_engine_command",
                        lambda environment=None: pytest.fail("fell back to the installation"))
    with pytest.raises(engine_client.EngineError, match="restart this session"):
        engine_client.engine_base_command()


def test_fence_lifecycle(home: Path) -> None:
    assert not follow.fence_active(home)
    assert follow.wait_for_fence(home, timeout=0)
    follow.raise_fence(home, "m-1", 30)
    assert follow.fence_active(home)
    assert not follow.wait_for_fence(home, timeout=0, interval=0)
    assert not (follow.folder(home) / "fence-waiters").exists() or not os.listdir(
        follow.folder(home) / "fence-waiters")
    assert not follow.lower_fence(home, "other")
    assert follow.fence_active(home, at=time.time() + 3600) is False
    assert follow.lower_fence(home, "m-1")
    assert not follow.fence_active(home)


def test_fence_never_holds_its_own_migration(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    follow.raise_fence(home, "m-1", 30)
    monkeypatch.setenv(follow.FENCE_OWNER_ENV, "m-other")
    assert not follow.wait_for_fence(home, timeout=0, interval=0)
    monkeypatch.setenv(follow.FENCE_OWNER_ENV, "m-1")
    assert follow.fence_active(home)
    assert follow.wait_for_fence(home, timeout=0, interval=0)


def _expiry(home: Path) -> int:
    fence = follow.read_fence(home)
    assert fence is not None
    return int(fence["expiresAt"])


def test_a_fence_is_renewed_only_while_it_still_holds(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1_000_000.0]
    monkeypatch.setattr(follow, "now", lambda: clock[0])
    follow.raise_fence(home, "m-1", 30)
    assert follow.renew_fence(home, "m-1", 120)
    assert _expiry(home) == 1_000_120
    assert not follow.renew_fence(home, "m-other", 600)
    # Too close to expiry, or past it: fenced writers may already have resumed.
    clock[0] = 1_000_116.0
    assert not follow.renew_fence(home, "m-1", 600)
    clock[0] = 1_000_500.0
    assert not follow.renew_fence(home, "m-1", 600)
    assert _expiry(home) == 1_000_120


@pytest.mark.parametrize("lost", [False, True])
def test_fence_renewal_retries_only_after_rechecking_current_owner(
    home: Path, monkeypatch: pytest.MonkeyPatch, lost: bool,
) -> None:
    follow.raise_fence(home, "m-1", 60)
    original = follow._write
    attempts: list[str] = []

    def write(path: Path, data: bytes, **options: Any) -> None:
        if path.name == "fence":
            attempts.append(data.decode("ascii"))
            if len(attempts) == 1:
                if lost:
                    original(path, f"{os.getpid()} {int(follow.now()) + 60} m-2\n".encode("ascii"))
                raise PermissionError("fixture replacement error")
        original(path, data, **options)

    monkeypatch.setattr(follow, "_write", write)
    assert (follow.renew_fence(home, "m-1", 120) is None) is lost
    record = follow.read_fence(home)
    assert record is not None
    assert record["migrationId"] == ("m-2" if lost else "m-1")
    assert len(attempts) == (1 if lost else 2)


def test_a_fence_heartbeat_extends_until_stopped_and_reports_a_lost_fence(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1_000_000.0]
    monkeypatch.setattr(follow, "now", lambda: clock[0])
    follow.raise_fence(home, "m-1", 30)
    heartbeat = follow.FenceHeartbeat(home, "m-1", seconds=30, interval=0.01).start()
    try:
        for _ in range(5):
            clock[0] += 20.0
            deadline = time.monotonic() + 10
            while _expiry(home) < clock[0] + 29 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert follow.fence_active(home)
        # Another migration's fence is never extended or replaced. Raise it
        # between beats: one migration owns the maintenance record at a time, so
        # only this test can race a beat already reading the old fence.
        with heartbeat._lock:
            follow.raise_fence(home, "m-2", 5)
        heartbeat.beat()
    finally:
        errors = heartbeat.stop()
    assert not any(thread.name == "footprint-fence" for thread in threading.enumerate())
    assert follow.read_fence(home)["migrationId"] == "m-2"  # type: ignore[index]
    assert errors and all("fence-lost" in error for error in errors), errors


def _failing_reads(monkeypatch: pytest.MonkeyPatch, path: Path) -> list[int]:
    """Make reads of ``path`` raise as Windows does while it is being replaced.

    Returns the number of reads still to fail; ``-1`` fails every read.
    """
    left = [0]
    read_text = Path.read_text

    def failing(self: Path, *args: object, **kwargs: object) -> str:
        if self == path and left[0]:
            if left[0] > 0:
                left[0] -= 1
            raise PermissionError(13, "Permission denied", str(self))
        return read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", failing)
    return left


def test_a_fence_being_replaced_is_reread_and_an_unreadable_one_holds_writers(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(follow.FENCE_OWNER_ENV, raising=False)
    monkeypatch.setattr(follow, "_FENCE_READ_PAUSE", 0.0, raising=False)
    follow.raise_fence(home, "m-1", 60)
    left = _failing_reads(monkeypatch, follow.folder(home) / "fence")
    left[0] = 3
    assert follow.read_fence(home)["migrationId"] == "m-1"  # type: ignore[index]
    assert follow.fence_active(home)
    # Still unreadable: never taken for no fence, and the heartbeat reports a
    # transient error rather than a lost fence.
    left[0] = -1
    with pytest.raises(PermissionError):
        follow.read_fence(home)
    assert follow.fence_active(home)
    with pytest.raises(follow.FenceRefused, match=r"write fence is unreadable or invalid.*migrate --status"):
        follow.admit(home, timeout=0)
    heartbeat = follow.FenceHeartbeat(home, "m-1", seconds=30, interval=60)
    heartbeat.beat()
    assert heartbeat.errors and not any("fence-lost" in error for error in heartbeat.errors)
    left[0] = 0
    assert follow.lower_fence(home, "m-1")


def test_admission_holds_writers_until_the_fence_lowers(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(follow.FENCE_OWNER_ENV, raising=False)
    follow.admit(home, timeout=0)
    follow.raise_fence(home, "m-1", 60)
    with pytest.raises(follow.FenceRefused, match="m-1 is copying state"):
        follow.admit(home, timeout=0)
    monkeypatch.setenv(follow.FENCE_OWNER_ENV, "m-1")
    follow.admit(home, timeout=0)
    monkeypatch.delenv(follow.FENCE_OWNER_ENV)
    lowering = threading.Timer(0.3, follow.lower_fence, (home, "m-1"))
    lowering.start()
    try:
        follow.admit(home, timeout=30)
    finally:
        lowering.join()
    assert not follow.fence_active(home)


def test_the_selected_record_rename_is_made_durable(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    synced: list[Path] = []
    monkeypatch.setattr(follow, "_sync_directory", synced.append)
    _publish(home, "new")
    assert synced == [follow.folder(home)]


def test_fence_of_an_exited_owner_is_inactive(home: Path) -> None:
    child = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                           capture_output=True, text=True, check=True,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    pid = int(child.stdout)
    write(follow.folder(home) / "fence", f"{pid} {int(time.time()) + 600} m-1\n")
    assert not follow.fence_active(home)


def test_waiters_are_registered_while_waiting(home: Path) -> None:
    follow.raise_fence(home, "m-1", 30)
    # The base interpreter avoids a venv redirector (the handle must be the
    # waiting process), so it is told where this package lives.
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[2])\n"
        "from worktree_manager import footprint_follow as f\n"
        "sys.exit(0 if f.wait_for_fence(Path(sys.argv[1]), timeout=20, interval=0.05,\n"
        "                               register=True) else 3)\n"
    )
    package_root = str(Path(follow.__file__).resolve().parents[1])
    waiter = subprocess.Popen(
        [getattr(sys, "_base_executable", None) or sys.executable, "-c", script, str(home),
         package_root],
        env={**os.environ}, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        deadline = time.monotonic() + 20
        while waiter.pid not in follow.waiters(home):
            assert waiter.poll() is None, f"the waiter exited early ({waiter.returncode})"
            assert time.monotonic() < deadline, "the waiter never registered"
            time.sleep(0.05)
        # Bound to this fence and to the waiting process's own incarnation.
        assert follow.waiters(home, "m-1") == {waiter.pid: follow.started_token(waiter.pid)}
        # The census excuses a waiter only when its recorded start matches; a
        # platform without a process start time (macOS) records ``-`` instead.
        ticks = processes.start_ticks(waiter.pid)
        assert follow.started_token(waiter.pid) == ("-" if ticks is None else str(ticks))
        if sys.platform == "win32" or sys.platform.startswith("linux"):
            assert ticks is not None
        assert follow.waiters(home, "m-0") == {}
        follow.lower_fence(home, "m-1")
        assert waiter.wait(timeout=30) == 0
    finally:
        if waiter.poll() is None:
            waiter.terminate()
            waiter.wait(timeout=30)
    assert follow.waiters(home) == {}


def test_a_long_lived_process_waits_at_the_fence_unregistered(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An engine worker or Picker thread admitting a write while another thread
    # still writes the outgoing footprint must stay a drain holder: only a
    # fresh CLI process (admit_command) registers as an excused waiter.
    monkeypatch.delenv(follow.FENCE_OWNER_ENV, raising=False)
    follow.raise_fence(home, "m-1", 30)
    refused: list[BaseException] = []

    def worker() -> None:
        try:
            follow.admit(home, timeout=1.5)
        except follow.FenceRefused as error:
            refused.append(error)

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            assert os.getpid() not in follow.waiters(home)
            time.sleep(0.05)
    finally:
        thread.join(timeout=30)
    assert refused and "m-1 is copying state" in str(refused[0])
    assert follow.waiters(home) == {}


def test_a_failed_recovery_holds_writers_until_the_selector_is_repaired(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(follow.FENCE_OWNER_ENV, raising=False)
    selector = home / ".copilot-extensions" / "install-footprint"
    follow.hold_recovery(home, "m-1")
    # A readable selector never binds the hold (a leftover marker is inert).
    follow.admit(home, timeout=0)
    assert follow.recovery_hold(home) is None
    write(selector, "newer\n")
    assert follow.recovery_hold(home) == "m-1"
    with pytest.raises(follow.FenceRefused, match="m-1 left the install-footprint selector"):
        follow.admit(home, timeout=0)
    write(selector, "legacy\n")
    follow.admit(home, timeout=0)


def test_a_recovery_hold_published_while_admission_waits_still_refuses(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A failed compensation publishes its hold and then lowers the fence; a
    # writer already parked at that fence must not be admitted past the hold.
    monkeypatch.delenv(follow.FENCE_OWNER_ENV, raising=False)
    follow.raise_fence(home, "m-1", 30)
    waiting = threading.Event()
    original = follow.wait_for_fence

    def parked(*args: Any, **kwargs: Any) -> Any:
        waiting.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(follow, "wait_for_fence", parked)
    outcome: list[object] = []

    def worker() -> None:
        try:
            follow.admit(home, timeout=20)
        except follow.FenceRefused as error:
            outcome.append(error)
        else:
            outcome.append("admitted")

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert waiting.wait(timeout=10)
        time.sleep(0.2)
        write(home / ".copilot-extensions" / "install-footprint", "newer\n")
        follow.hold_recovery(home, "m-1")
        assert follow.lower_fence(home, "m-1")
    finally:
        thread.join(timeout=30)
    assert len(outcome) == 1 and outcome[0] != "admitted"
    assert "m-1 left the install-footprint selector" in str(outcome[0])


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


def test_engine_operations_wait_at_the_fence(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine_client, "_ENGINE_CMD_OVERRIDE", None)
    monkeypatch.delenv(follow.FENCE_OWNER_ENV, raising=False)
    monkeypatch.setattr(follow, "FENCE_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(engine_client, "installed_engine_command",
                        lambda environment=None: pytest.fail("resolved behind the fence"))
    follow.raise_fence(home, "m-1", 60)
    with pytest.raises(engine_client.EngineError, match="m-1 is copying state"):
        engine_client.engine_base_command()


def _legacy_config(home: Path) -> bytes | None:
    path = home / ".worktree-manager" / source_config.CONFIG_NAME
    return path.read_bytes() if path.exists() else None


def test_source_writes_wait_at_the_fence_then_follow_the_move(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager.__main__ import main

    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    monkeypatch.delenv(follow.FENCE_OWNER_ENV, raising=False)
    before = _legacy_config(home)
    follow.raise_fence(home, "m-1", 60)
    monkeypatch.setattr(follow, "FENCE_WAIT_SECONDS", 0.05)
    with pytest.raises(follow.FenceRefused):
        source_config.set_source(ref="canary")
    with pytest.raises(follow.FenceRefused):
        source_config.reset_source()
    assert main(["source", "set", "--ref", "canary"]) == 75
    assert _legacy_config(home) == before

    # Held across the copy, the write lands where the migration settled.
    def settle() -> None:
        _publish(home, "new")
        follow.lower_fence(home, "m-1")

    monkeypatch.setattr(follow, "FENCE_WAIT_SECONDS", 30.0)
    settling = threading.Timer(0.3, settle)
    settling.start()
    try:
        source_config.set_source(ref="canary")
    finally:
        settling.join()
    selected = home / ".copilot-extensions" / "apps" / "worktree-manager"
    assert source_config.configured_source(selected)[1] == "canary"
    assert _legacy_config(home) == before


def test_an_installed_runtime_never_falls_back_to_the_unselected_footprint(
    home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    searched: list[Path] = []

    def select(root: Path) -> Path | None:
        searched.append(root)
        return None

    monkeypatch.setattr(agent_plugin_runtime, "_select_complete_slot", select)
    monkeypatch.setattr(agent_plugin_runtime, "_validated_legacy_root",
                        lambda root, plugin_id: root)
    environment = {
        name: value for name, value in os.environ.items()
        if not name.startswith(("COPILOT_EXTENSIONS_", "AGENT_"))
    }
    environment.update(HOME=str(home), USERPROFILE=str(home))
    resolve = agent_plugin_runtime.resolve_installed_plugin_slot
    assert resolve("agent-worktrees", environment=environment) is None
    assert searched == [home / ".agent-worktrees"]
    _publish(home, "new")
    searched.clear()
    assert resolve("agent-worktrees", environment=environment) is None
    assert searched == [home / ".copilot-extensions" / "apps" / "agent-worktrees"]
