from __future__ import annotations

import json
import hashlib
import os
import runpy
import shlex
import shutil
import subprocess
import sys
import time
import venv
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from agent_dispatch import supervisor_native_lifecycle as native
from agent_dispatch.supervisor_daemon import SupervisorDaemon
from agent_dispatch.supervisor_registration import SELF_UPDATE_EXIT_CODE
from tests.test_supervisor_daemon import FakeClient, FakeLauncher, FakeLock, _daemon as _fake_daemon, _reg
from tests.source_publication_fixture import environment

PLUGIN = Path(__file__).resolve().parents[1]
UNIT = "agent-dispatch-supervisor.service"
_daemon = cast(Callable[..., SupervisorDaemon], _fake_daemon)
_launcher = cast(Callable[[], FakeLauncher], FakeLauncher)


def _native_identity(monkeypatch: pytest.MonkeyPatch, unit: str = UNIT) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT", unit)
    monkeypatch.setenv("AGENT_DISPATCH_SUPERVISOR_MAIN_PID", str(os.getpid()))
    read_text = Path.read_text

    def read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.as_posix() == "/proc/self/cgroup":
            return f"0::/user.slice/app.slice/{unit}\n"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)


def test_native_identity_requires_main_pid_and_exact_unit_cgroup(monkeypatch: pytest.MonkeyPatch) -> None:
    _native_identity(monkeypatch)
    assert native.native_restart_unit() == UNIT
    monkeypatch.setenv("AGENT_DISPATCH_SUPERVISOR_MAIN_PID", str(os.getpid() + 1))
    with pytest.raises(native.NativeOwnershipUnconfirmed, match="main-PID"):
        native.native_restart_unit()
    monkeypatch.setenv("AGENT_DISPATCH_SUPERVISOR_MAIN_PID", str(os.getpid()))
    monkeypatch.setenv("AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT", "agent-dispatch-supervisor-other.service")
    with pytest.raises(native.NativeOwnershipUnconfirmed, match="cgroup"):
        native.native_restart_unit()
    monkeypatch.setattr(sys, "platform", "darwin")
    assert native.native_restart_unit() is None
    monkeypatch.setattr(sys, "platform", "win32")
    assert native.native_restart_unit() is None


def test_native_handoff_drains_releases_returns_restart_code_without_successor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _native_identity(monkeypatch)
    launcher = _launcher()
    lock = FakeLock(granted=True)
    spawned: list[tuple[object, ...]] = []
    daemon = _daemon(
        FakeClient([_reg("example")]), launcher, lock=lock,
        self_update_enabled=True, self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path, self_update_running_version="1.0.0",
        self_update_stale_target=lambda *_: tmp_path / "new/bin/python",
        self_update_spawn=lambda *args: spawned.append(args),
    )
    assert daemon.serve() == SELF_UPDATE_EXIT_CODE == 42
    assert spawned == []
    assert lock.released
    assert launcher.proc_for("example").terminated
    events = [json.loads(line) for line in (tmp_path / "lifecycle.log").read_text().splitlines()]
    assert events[-1]["detail"]["reason"] == "native-restart-requested"
    assert events[-1]["detail"]["unit"] == UNIT
    assert events[-1]["outcome"] == "begin"
    assert "spawn-request-returned" not in {e["detail"]["reason"] for e in events}


@pytest.mark.parametrize("failure", ["unreadable", "pid-mismatch", "cgroup-mismatch"])
def test_unconfirmed_native_identity_defers_before_draining_or_releasing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture, failure: str,
) -> None:
    _native_identity(monkeypatch)
    read_text = Path.read_text

    def read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.as_posix() == "/proc/self/cgroup":
            raise PermissionError("fixture identity unavailable")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    if failure == "pid-mismatch":
        monkeypatch.setenv("AGENT_DISPATCH_SUPERVISOR_MAIN_PID", str(os.getpid() + 1))
    elif failure == "cgroup-mismatch":
        monkeypatch.setattr(Path, "read_text", read_text)
        monkeypatch.setenv("AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT", "agent-dispatch-supervisor-other.service")
    launcher = _launcher()
    lock = FakeLock(granted=True)
    spawned: list[tuple[object, ...]] = []
    daemon = _daemon(
        FakeClient([_reg("example")]), launcher, lock=lock,
        self_update_enabled=True, self_update_argv=["supervise", "serve"],
        self_update_install_dir=lambda: tmp_path, self_update_running_version="1.0.0",
        self_update_stale_target=lambda *_: tmp_path / "new/bin/python",
        self_update_spawn=lambda *args: spawned.append(args),
    )
    assert daemon.acquire_singleton()
    daemon.reconcile_once()
    assert not daemon._maybe_self_update()
    assert not lock.released
    assert not launcher.proc_for("example").terminated
    assert not spawned
    assert daemon._self_update_last_spawn is None
    assert "self-update deferred" in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="POSIX native launcher contract")
def test_stable_supervisor_launcher_resolves_active_slot_instead_of_installer_pin(tmp_path: Path) -> None:
    env = environment(tmp_path)
    uv = shutil.which("uv")
    assert uv is not None, "The managed test runner requires uv"
    env["PATH"] = str(Path(uv).parent) + os.pathsep + env["PATH"]
    env["UV_PYTHON_INSTALL_DIR"] = str(tmp_path / "managed-python")
    env["UV_CACHE_DIR"] = str(tmp_path / "uv-cache")
    env["COPILOT_HOME"] = str(Path(env["HOME"]) / ".copilot")
    install = Path(env["HOME"]) / ".agent-dispatch"
    (install / "bin").mkdir(parents=True)
    payload = tmp_path / "payload"
    shutil.copytree(
        PLUGIN, payload,
        ignore=shutil.ignore_patterns(
            ".git", ".venv", "__pycache__", ".pytest_cache", "tests", "build", "dist",
        ),
    )
    previous_path = sys.path[:]
    try:
        materializer = runpy.run_path(str(PLUGIN.parents[1] / "tools/materialize_main.py"))
        messages = materializer["materialize_payload_invocation_into"](
            source_consumer_dir=PLUGIN, dest_consumer_dir=payload, canonical_root=PLUGIN.parents[1],
        )
    finally:
        sys.path[:] = previous_path
    assert not any(message.startswith("SKIP ") for message in messages), messages
    shutil.copytree(
        payload / "scripts/_bootstrap_python", install / "bin/_bootstrap_python",
    )
    shutil.copy(
        payload / "scripts/bootstrap-python-version.txt", install / "bin/bootstrap-python-version.txt",
    )
    for name in ("resolve-runtime.sh", "runtime-gate.sh"):
        shutil.copy(PLUGIN / "scripts" / name, install / "bin" / name)
    shutil.copytree(
        PLUGIN / "scripts/installation-context", install / "bin/installation-context",
    )
    (install / "payload-dir").write_text(str(payload), encoding="utf-8")
    prepared = subprocess.run(
        ["/bin/bash", str(install / "bin/_bootstrap_python/select.sh"), "Prepare"],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    for version in ("1.0.0", "2.0.0"):
        slot = install / "versions" / version
        venv.EnvBuilder(with_pip=False).create(slot)
        (slot / ".install-complete.json").write_text(json.dumps({
            "version": version, "completed_at": "1970-01-01T00:00:00Z", "pid": 100,
        }))
        package = slot / (
            f"lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages/agent_dispatch"
        )
        package.mkdir()
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "__main__.py").write_text(
            "import json, os, sys\n"
            "assert os.environ['AGENT_DISPATCH_SUPERVISOR_MAIN_PID'] == str(os.getpid())\n"
            f"assert os.environ['AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT'] == {UNIT!r}\n"
            f"print(json.dumps({{'version': {version!r}, 'python': sys.executable, "
            "'args': sys.argv[1:]}))\n",
            encoding="utf-8",
        )
    (install / "current-version").write_text("2.0.0")
    text = (PLUGIN / "scripts/install.sh").read_text()
    start = text.index("_write_supervisor_launcher() {")
    function = text[start:text.index("\n}\n", start) + 2]
    launcher = install / "supervise-service.sh"
    script = "\n".join([
        "set -euo pipefail", function,
        f"INSTALL_DIR={shlex.quote(str(install))}",
        f"SUPERVISOR_LAUNCHER={shlex.quote(str(launcher))}",
        f"VENV_PYTHON={shlex.quote(str(install / 'versions/1.0.0/bin/python'))}",
        "_write_supervisor_launcher",
    ])
    subprocess.run(["/bin/bash"], input=script, text=True, check=True, timeout=10, env=env)
    result = subprocess.run(
        [str(launcher), "--systemd-unit", UNIT], env=dict(env, AGENT_DISPATCH_SUPERVISE_MODE="serve",
            AGENT_DISPATCH_SUPERVISE_MACHINE="host-a",
            AGENT_DISPATCH_SUPERVISOR_SYSTEMD_UNIT="malformed-override"),
        capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "version": "2.0.0", "python": str(install / "versions/2.0.0/bin/python"),
        "args": ["supervise", "serve", "--legacy-env", "--interval", "30", "--machine", "host-a"],
    }
    unit_text = text[text.index("_install_supervisor_unit() {"):]
    assert "Restart=on-failure" in unit_text
    assert "SuccessExitStatus=42" not in unit_text
    assert "ExecStart=$SUPERVISOR_LAUNCHER --systemd-unit $unit" in unit_text


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd primary supervisor")
@pytest.mark.parametrize("legacy, trailing_slash", [(False, False), (True, False), (False, True)])
def test_primary_unit_matches_the_posix_installer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, legacy: bool, trailing_slash: bool,
) -> None:
    from agent_dispatch.supervisor_native_source import primary_unit

    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / (".agent-dispatch" if legacy else "Test Space/apps/agent-dispatch")
    spelling = str(root) + ("/" if trailing_slash else "")
    installer = (PLUGIN / "scripts/install.sh").read_text()
    start = installer.index('INSTALL_DIR="${INSTALL_DIR:-$HOME/.agent-dispatch}"')
    suffix_script = installer[start:installer.index('VENV_DIR="$INSTALL_DIR/.venv"', start)]
    unit_start = installer.index('SUPERVISOR_UNIT_BASE="agent-dispatch-supervisor')
    unit_script = installer[unit_start:installer.index('UNIT_DIR="$HOME', unit_start)]
    result = subprocess.run(
        ["/bin/bash"], input=suffix_script + unit_script + 'printf "%s\\n" "$SUPERVISOR_UNIT"',
        capture_output=True, check=True, text=True, timeout=5,
        env={**os.environ, "INSTALL_DIR": spelling},
    )
    assert primary_unit(spelling) == result.stdout.strip()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux systemd primary supervisor")
@pytest.mark.parametrize("observation", [
    "ready", "main-pid", "foreign-pid", "wrong-owner", "reused-birth", "missing-artifact", "wrong-settings",
    "wrong-profile", "wrong-cycle", "forward", "detached-coordinator", "foreign-unit-receipt",
    "trailing-slash", "trailing-slash-forward", "mismatched-unit-spelling", "registration-retry",
    "registration-payload-change", "launcher-path", "staging-retry",
])
def test_source_start_requires_the_native_primarys_own_completed_cycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, observation: str,
) -> None:
    import agent_dispatch
    from agent_dispatch import (
        pool_source_snapshot, remote_dispatch, source_start, supervise_cli,
        supervisor_daemon, supervisor_native_source, supervisor_source, supervisor_status_io,
    )
    from agent_dispatch.config import run_dir
    from agent_dispatch.single_instance import SingleInstance, lock_path_for
    from agent_dispatch.supervise_registration_cli import build_profile_parser
    from agent_dispatch.supervisor_registration import ReconcileSummary, supervisor_lease_scope
    from agent_procutil.daemon_instances import DaemonInstanceGuard

    root = tmp_path / "Test Space" / "apps" / "agent-dispatch"
    root.mkdir(parents=True)
    spelling = str(root) + ("/" if observation.startswith("trailing-slash") else "")
    suffix = hashlib.sha256(os.fsencode(spelling).lower()).hexdigest()[:12]
    unit = f"agent-dispatch-supervisor-{suffix}.service"
    profile = root / "supervisor.env"
    profile_text = "AGENT_DISPATCH_SUPERVISE_MODE=serve\nAGENT_DISPATCH_SUPERVISE_MACHINE=fixture\n"
    if observation == "launcher-path":
        profile_path = "/opt/tools:/usr/bin:/bin"
        profile_text += f"PATH={profile_path}\n"
        home = os.environ["HOME"]
        monkeypatch.setenv("PATH", f"{home}/.local/bin:{home}/.bun/bin:{profile_path}")
    profile.write_text(profile_text, encoding="utf-8")
    version = f"1.2.3+source.{'a' * 40}.{'b' * 16}.profile.{'c' * 16}"
    (root / "current-version").write_text(version, encoding="utf-8")
    for module in (agent_dispatch, source_start, supervise_cli, supervisor_native_source, supervisor_source):
        monkeypatch.setattr(module, "__version__", version)
    _native_identity(monkeypatch, unit)
    monkeypatch.setenv("AGENT_DISPATCH_SUPERVISOR_ENV_FILE", f"{spelling}/supervisor.env")
    monkeypatch.setenv("AGENT_DISPATCH_SUPERVISE_MODE", "serve")
    monkeypatch.setenv("AGENT_DISPATCH_SUPERVISE_MACHINE", "fixture")
    monkeypatch.setenv("AGENT_DISPATCH_SUPERVISOR_SELF_UPDATE", "0")
    monkeypatch.setattr(source_start, "require_selected_source", lambda: root)
    monkeypatch.setattr(source_start, "_SUPERVISOR_READINESS_TIMEOUT_S", 0)
    monkeypatch.setattr(remote_dispatch, "is_peer_machine", lambda _: False)
    monkeypatch.setattr(
        pool_source_snapshot, "read_supervisor_declarations",
        lambda *_args, **_kwargs: pool_source_snapshot.DeclarationRead((), True),
    )
    monkeypatch.setattr(
        supervisor_source, "spawn_candidate",
        lambda *_args, **_kwargs: pytest.fail("native owner must not acquire a detached candidate"),
    )
    pid = os.getpid()
    authoritative_pid = pid
    adds: list[Path] = []
    staged: list[Path] = []
    clock = [time.monotonic()]
    retry = observation in {"registration-retry", "registration-payload-change"}
    staging_retry = observation == "staging-retry"
    if staging_retry:
        original_rename = os.rename

        def fail_then_rename(source: Path, target: Path) -> None:
            if target.parent.name == "supervisor-candidates":
                staged.append(source)
                if len(staged) == 1:
                    raise OSError("test transient rename refusal")
            original_rename(source, target)

        monkeypatch.setattr(os, "rename", fail_then_rename)
    if retry:
        original_add = DaemonInstanceGuard.add_artifact

        def fail_then_register(guard: DaemonInstanceGuard, path: Path | str) -> None:
            adds.append(Path(path))
            if len(adds) == 1:
                raise OSError("test registry temporarily unavailable")
            original_add(guard, path)

        monkeypatch.setattr(DaemonInstanceGuard, "add_artifact", fail_then_register)
    if retry or staging_retry:
        monkeypatch.setattr(supervisor_native_source, "time", SimpleNamespace(
            monotonic=lambda: clock[0], sleep=time.sleep,
        ))
    original_read = Path.read_text

    def read(path: Path, *args: Any, **kwargs: Any) -> str:
        if path == Path(f"/proc/{pid}/cgroup"):
            return f"0::/user.slice/app.slice/{unit}\n"
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)

    def systemctl(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert command == ["systemctl", "--user", "show", "--property=MainPID", "--value", unit]
        return subprocess.CompletedProcess(command, 0, stdout=f"{authoritative_pid}\n", stderr="")

    monkeypatch.setattr(supervisor_native_source, "subprocess", SimpleNamespace(
        run=systemctl, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    cli_arguments = ["supervise", "serve", "--legacy-env", "--interval", "30", "--machine", "fixture"]
    monkeypatch.setattr(sys, "argv", ["agent-dispatch", *cli_arguments])
    args = build_profile_parser().parse_args(cli_arguments)
    plan = source_start.supervisor_plan(root)
    assert isinstance(plan, source_start.SupervisorStartupPlan)
    scope = supervisor_lease_scope(plan.machine, plan.env)
    clients: list[dict[str, bool]] = []

    @contextmanager
    def client(_args: Any, **options: bool) -> Iterator[object]:
        clients.append(options)
        yield object()

    monkeypatch.setattr(supervise_cli, "_client", client)
    monkeypatch.setattr(supervise_cli, "configure_file_logging", lambda _: None)
    monkeypatch.setattr("agent_dispatch.procutil.relocate_off_payload", lambda: None)

    def verify() -> None:
        nonlocal authoritative_pid
        candidate_directory = root / "run" / "supervisor-candidates"
        status_path = supervisor_status_io.runtime_status_path(scope)
        if observation == "detached-coordinator":
            assert not candidate_directory.exists() and not status_path.exists()
        else:
            path, = candidate_directory.glob("*.json")
            record = json.loads(path.read_text())
            status = json.loads(status_path.read_text())
            if observation == "main-pid":
                authoritative_pid += 1
            elif observation == "foreign-pid":
                record["generation"]["pid"] += 1
            elif observation == "wrong-owner":
                record["owner"]["pid"] += 1
            elif observation == "reused-birth":
                record["birth"] = "linux:wrong-birth"
            elif observation == "missing-artifact":
                from agent_procutil import daemon_instances

                inspect = daemon_instances.inspect_instance

                def without_owned_artifact(*args: Any, **kwargs: Any) -> dict[str, str] | None:
                    row = inspect(*args, **kwargs)
                    return {**row, "artifact_count": "0"} if row is not None else None

                monkeypatch.setattr(daemon_instances, "inspect_instance", without_owned_artifact)
            elif observation == "wrong-settings":
                record["settings"]["interval"] = 5
            elif observation == "foreign-unit-receipt":
                record["native_unit"] = UNIT
            elif observation == "mismatched-unit-spelling":
                record["native_profile_spelling"] = str(profile.parent) + "//supervisor.env"
            elif observation == "wrong-profile":
                status["profile_binding"]["generation"] = "wrong-profile"
            elif observation == "wrong-cycle":
                status["completed_cycle"]["generation"]["start_token"] = "previous-process"
            elif observation in {"forward", "trailing-slash-forward"}:
                status["runtime_version"] = "older-generation"
            if observation in {
                "foreign-pid", "wrong-owner", "reused-birth", "wrong-settings",
                "foreign-unit-receipt", "mismatched-unit-spelling",
            }:
                path.write_text(json.dumps(record))
            if observation in {"wrong-profile", "wrong-cycle", "forward", "trailing-slash-forward"}:
                status_path.write_text(json.dumps(status))
        if observation in {"ready", "trailing-slash", "registration-retry", "launcher-path", "staging-retry"}:
            assert source_start.ensure_supervisor(root, plan=plan) == {"status": "ready", "pid": pid}
        else:
            message = {
                "main-pid": "MainPID does not match",
                "forward": "requires cutover by its native unit owner",
                "trailing-slash-forward": "requires cutover by its native unit owner",
            }.get(observation, "prepared owner and completed cycle remain unconfirmed")
            with pytest.raises(RuntimeError, match=message):
                source_start.ensure_supervisor(root, plan=plan)

    publications: list[Callable[[], None]] = []

    def serve(daemon: SupervisorDaemon, **callbacks: Any) -> int:
        assert "source_admission" not in callbacks
        with SingleInstance(lock_path_for(run_dir(), scope)) as acquired:
            assert acquired
            if observation != "detached-coordinator":
                callbacks["on_cycle_start"](1, time.time() - 1)
                callbacks["on_cycle"](ReconcileSummary())
                assert not (root / "run" / "supervisor-candidates").exists()
                publications.pop()()
                if staging_retry:
                    assert len(staged) == 1 and not staged[0].exists()
                    clock[0] += 2
                    callbacks["on_cycle"](ReconcileSummary())
                    publications.pop()()
                    assert len(staged) == 2 and staged[0] != staged[1] and not staged[1].exists()
                if retry:
                    assert len(adds) == 1
                    with pytest.raises(RuntimeError, match="prepared owner and completed cycle remain unconfirmed"):
                        source_start.ensure_supervisor(root, plan=plan)
                    callbacks["on_cycle"](ReconcileSummary())
                    publications.pop()()
                    assert len(adds) == 1
                    if observation == "registration-payload-change":
                        path = adds[0]
                        inode = path.stat().st_ino
                        changed = json.loads(path.read_text())
                        changed["settings"]["interval"] = 5
                        path.write_text(json.dumps(changed))
                        assert path.stat().st_ino == inode
                    clock[0] += 2
                    callbacks["on_cycle"](ReconcileSummary())
                    publications.pop()()
                    if observation == "registration-payload-change":
                        assert len(adds) == 1
                    else:
                        assert len(adds) == 2 and adds[0] == adds[1]
            verify()
        return 0

    def publish_start(_daemon: Any, cycle: int, started: float, publish: Any) -> None:
        publish(cycle, started)

    def publish_completion(_daemon: Any, summary: Any, publish: Any) -> None:
        publications.append(lambda: publish(summary, 1, time.time() - 1))

    monkeypatch.setattr(supervisor_daemon.SupervisorDaemon, "serve", serve)
    monkeypatch.setattr(supervisor_daemon.SupervisorDaemon, "queue_cycle_start", publish_start)
    monkeypatch.setattr(supervisor_daemon.SupervisorDaemon, "queue_final_runtime_status", publish_completion)
    assert supervise_cli._cmd_supervise(args) == 0
    assert clients == [{"ensure": False, "allow_ssh_failover": False}]
