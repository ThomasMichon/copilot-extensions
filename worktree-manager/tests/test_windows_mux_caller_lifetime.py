"""Native PSMux lifetime across a strict launching-caller Job."""

import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from uuid import uuid4

import pytest

from agent_procutil import no_window_kwargs, spawn_sync_in_kill_on_close_job
from agent_remote_driver import mux_creation, worktree_mux_request
from agent_remote_driver.mux_observation import observe_psmux
from agent_remote_driver.session_host.osutil import pid_alive, process_start_time
from worktree_manager import mux_daemon, mux_host_creation


_CALLER = """
import json, os, subprocess, time
from pathlib import Path
import sys
from agent_procutil import no_window_kwargs
sys.path.insert(0, os.environ["FIXTURE_TOOLKIT"])
from plugin_test_command_safety import SANDBOX_ENV, install_command_guard, validate_private_mux_args
sandbox = Path(os.environ[SANDBOX_ENV])
install_command_guard(sandbox)
scope = validate_private_mux_args(json.loads(os.environ["FIXTURE_MUX_SCOPE"]),
                                  sandbox=sandbox, cwd=Path.cwd())
argv = json.loads(os.environ["FIXTURE_MUX_REQUEST"])
if argv:
    if argv[1:3] != scope:
        raise ValueError("Mismatched fixture namespace")
    subprocess.run(argv, check=True, timeout=15, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, **no_window_kwargs())
    result = {}
else:
    from work_coalescing_singleton import client
    address, request = json.loads(os.environ["FIXTURE_MUX_HOST"])
    host, _, port = address["endpoint"].partition(":")
    health = client.request(host, int(port), address["token"],
                            kind="mux-cutover-health-v1", key="health",
                            payload={}, request_deadline_s=3)
    if health.get("windows_worktree_mux_create") != "windows-worktree-mux-create-v1":
        raise RuntimeError("Host mux launch capability unavailable")
    result = client.request(host, int(port), address["token"],
                            kind="windows-worktree-mux-create-v1", key=request["session"],
                            payload=request, request_deadline_s=20)
path = Path(os.environ["FIXTURE_CALLER_READY"])
temporary = path.with_suffix(".tmp")
temporary.write_text(json.dumps(result), encoding="utf-8")
temporary.replace(path)
time.sleep(60)
"""

_PANE = """
import os, time
from pathlib import Path
marker = Path(os.environ["FIXTURE_PANE_READY"])
temporary = marker.with_suffix(".tmp")
temporary.write_text(str(os.getpid()), encoding="utf-8")
temporary.replace(marker)
while not Path(os.environ["FIXTURE_PANE_RELEASE"]).exists():
    time.sleep(0.05)
"""


def _wait_for(check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 15
    while not check():
        if time.monotonic() >= deadline:
            pytest.fail("Native fixture did not settle")
        time.sleep(0.05)


def test_host_creation_does_not_dispatch_without_an_active_resident(tmp_path: Path) -> None:
    registry = mux_daemon.MuxMappingRegistry(tmp_path / "mappings.json")
    runtime = mux_daemon.MuxDaemonRuntime(tmp_path / "mappings.json", root=tmp_path, passive=True)
    dispatch = mux_daemon.build_compute(registry, runtime=runtime)
    result = dispatch(worktree_mux_request.KIND, {})
    assert result == {"contract": worktree_mux_request.KIND, "status": "rejected"}


def _request(session: str) -> dict[str, object]:
    return {"session": session, "argv": [
        "new-session", "-d", "-s", session, "-c", r"C:\worktree",
        "pwsh.exe", "-NoProfile", "-NoLogo", "-File", r"'C:\runtime\pane-launch.ps1'",
        "-Manifest", r"'C:\runtime\pane-args\aw-pane-abc012ab.json'",
    ]}


def test_host_request_accepts_full_worktree_id_and_can_observe_it(tmp_path: Path) -> None:
    session = "wt-" + "a" * 200
    assert worktree_mux_request.parse(_request(session))[0] == session
    assert observe_psmux(session, data_dir=tmp_path, _inventory=dict).status == "absent"
    with pytest.raises(ValueError):
        worktree_mux_request.parse(_request(session + "a"))
    assert observe_psmux(session + "a", data_dir=tmp_path, _inventory=dict).status == "unsupported"


@pytest.mark.parametrize(("phase", "status"), [
    ("before", "rejected"), ("after", "unknown"), ("competing-session", "joined"),
])
def test_host_result_preserves_the_creation_boundary(
    phase: str, status: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mux_host_creation, "supported", lambda: True)
    monkeypatch.setattr(mux_host_creation, "Path", lambda _: tmp_path)

    def create(*args: object, prepare: Callable[[], tuple[()]], **kwargs: object) -> None:
        if phase == "before":
            raise RuntimeError("before dispatch")
        if phase == "after":
            prepare()
            raise mux_creation.CreationUncertain("after dispatch")

    monkeypatch.setattr(mux_creation, "run_or_join", create)
    assert mux_host_creation.create(_request("wt-example")) == {
        "contract": worktree_mux_request.KIND, "status": status,
    }


@pytest.mark.parametrize("extra", [
    ["-e", "SSH_CONNECTION=stale"],
    ["-t", "another-session"],
    ["pwsh.exe", "-Command", "Write-Output invalid"],
])
def test_host_request_rejects_non_worktree_launch_arguments(extra: list[str]) -> None:
    request = {"session": "wt-example", "argv": [
        "new-session", "-d", "-s", "wt-example", "-c", r"C:\worktree", *extra,
        "pwsh.exe", "-NoProfile", "-NoLogo", "-File", r"'C:\runtime\pane-launch.ps1'",
        "-Manifest", r"'C:\runtime\pane-args\aw-pane-abc012ab.json'",
    ]}
    with pytest.raises(ValueError):
        worktree_mux_request.parse(request)


@pytest.mark.parametrize("host_side", [False, True], ids=["caller-job", "host-side"])
def test_psmux_and_pane_lifetime_follow_the_server_creator(
    host_side: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform != "win32" or os.environ.get("COPILOT_DRIVER_HEADED_MUX_E2E") != "1":
        pytest.skip("Explicitly select the isolated Windows PSMux lane")
    tools = Path(__file__).resolve().parents[2] / "tools"
    monkeypatch.syspath_prepend(str(tools))
    guard = importlib.import_module("plugin_test_command_safety")
    sandbox = Path(os.environ[guard.SANDBOX_ENV])
    guard.install_command_guard(sandbox)
    scope = guard.private_mux_args(tmp_path)
    guard.validate_private_mux_args(scope, sandbox=sandbox, cwd=tmp_path)
    binary = os.environ.get("PSMUX_TEST_BIN") or shutil.which("psmux.exe")
    assert binary
    for key, value in {
        "PATH": str(Path(binary).parent) + os.pathsep + os.environ["PATH"],
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PSMUX_CONFIG_FILE": os.devnull,
        "PSMUX_DATA_DIR": str(tmp_path / "psmux-data"),
        "PSMUX_NO_WARM": "1",
    }.items():
        monkeypatch.setenv(key, value)
    caller_ready, pane_ready, release = (tmp_path / name for name in (
        "caller-ready", "pane-ready", "pane-release",
    ))
    monkeypatch.setenv("FIXTURE_PANE_READY", str(pane_ready))
    monkeypatch.setenv("FIXTURE_PANE_RELEASE", str(release))
    pane = tmp_path / "pane.py"
    pane.write_text(_PANE, encoding="utf-8")
    pane_launch = tmp_path / "pane-launch.ps1"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "bin" / pane_launch.name, pane_launch)
    wrapper = tmp_path / "pane-wrapper.ps1"
    wrapper.write_text("param([string]$Python, [string]$Script)\n& $Python -I -B $Script\n", encoding="utf-8")
    manifest = tmp_path / "pane-args" / f"aw-pane-{uuid4().hex}.json"
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({
        "version": 1, "wrapper": str(wrapper), "argv": [sys.executable, str(pane)],
    }), encoding="utf-8")
    target = "wt-fixture-" + uuid4().hex

    def query(action: str, *args: str) -> subprocess.CompletedProcess[str]:
        assert action in {"has-session", "display-message", "kill-session"}
        return subprocess.run([binary, *scope, action, *args, "-t", target],
                              cwd=tmp_path, capture_output=True, text=True, timeout=5,
                              **no_window_kwargs())

    def quoted(path: Path) -> str:
        return "'" + str(path).replace("'", "''") + "'"

    def fixture_has_session(_: str, session: str, *, timeout: float = 2) -> bool:
        assert session == target
        result = query("has-session")
        assert result.returncode in (0, 1)
        return result.returncode == 0

    # The production inventory covers the host; this test owns only its private registry.
    monkeypatch.setattr(mux_creation, "has_session", fixture_has_session)
    run_session = mux_creation.run_session

    def scoped_session(
        argv: list[str], session: str, release: Callable[[], None],
        *, environment: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        assert session == target
        return run_session([argv[0], *scope, *argv[1:]], session, release, environment=environment)

    monkeypatch.setattr(mux_creation, "run_session", scoped_session)
    create = ["new-session", "-d", "-s", target, "-c", str(tmp_path), "pwsh.exe",
              "-NoProfile", "-NoLogo", "-File", quoted(pane_launch), "-Manifest", quoted(manifest)]
    if host_side:
        create[4:4] = ["-P", "-F", "#{pane_id}"]
    identity = ["-p", "#{pid}|#{session_id}:#{session_created}|#{pane_id}"]
    assert query("has-session").returncode == 1
    request = [] if host_side else [binary, *scope, *create]
    caller_env = dict(os.environ, **{
        "FIXTURE_MUX_REQUEST": json.dumps(request), "FIXTURE_CALLER_READY": str(caller_ready),
        "FIXTURE_MUX_SCOPE": json.dumps(scope), "FIXTURE_TOOLKIT": str(tools),
    })
    runtime = None
    caller = job = None
    try:
        if host_side:
            runtime = mux_daemon.MuxDaemonRuntime(
                tmp_path / "mappings.json", root=tmp_path / "resident",
            )
            runtime.start()
            assert runtime.server is not None
            caller_env["FIXTURE_MUX_HOST"] = json.dumps([
                runtime.server.rendezvous(), {"session": target, "argv": create},
            ])
        caller, job = spawn_sync_in_kill_on_close_job(
            [sys.executable, "-I", "-B", "-c", _CALLER],
            cwd=tmp_path, env=caller_env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            require_job=True, allow_breakaway=False, **no_window_kwargs(),
        )
        assert job is not None
        _wait_for(caller_ready.is_file)
        if host_side:
            launched = json.loads(caller_ready.read_text(encoding="utf-8"))
            assert launched["status"] == "created", launched
            assert launched["pane"].startswith("%")
        _wait_for(pane_ready.is_file)
        pid = int(pane_ready.read_text(encoding="utf-8"))
        birth = process_start_time(pid)
        original = query("display-message", *identity)
        assert original.returncode == 0, original.stderr
        server_pid = int(original.stdout.split("|", maxsplit=1)[0])
        server_birth = process_start_time(server_pid)
        assert birth and server_birth and pid_alive(pid) and pid_alive(server_pid)
        job.close()
        job = None
        caller.wait(timeout=10)
        if host_side:
            assert pid_alive(pid) and process_start_time(pid) == birth
            assert pid_alive(server_pid) and process_start_time(server_pid) == server_birth
            assert query("display-message", *identity).stdout == original.stdout
        else:
            _wait_for(lambda: not pid_alive(pid) and not pid_alive(server_pid))
            assert query("has-session").returncode == 1
    finally:
        if job is not None:
            job.close()
        if caller is not None:
            caller.wait(timeout=10)
        if runtime is not None:
            runtime.shutdown()
        release.touch()
        query("kill-session")
