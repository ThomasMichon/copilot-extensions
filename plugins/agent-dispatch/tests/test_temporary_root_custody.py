"""Custody and teardown regressions for temporary-root agent-dispatch servers."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Literal

import pytest

from agent_dispatch import __main__ as main_mod
from agent_dispatch import procutil, task_query_cli
from agent_procutil.daemon_instances import (
    DaemonInstanceReceipt,
    DaemonLeasePolicy,
    InstanceCleanupResult,
    cleanup_instance,
    daemon_test_lifecycle,
    inspect_instances,
)


def _win_kernel() -> Any:
    api = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    api.OpenProcess.restype = wintypes.HANDLE
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    api.CloseHandle.restype = wintypes.BOOL
    api.GetProcessTimes.argtypes = [wintypes.HANDLE] + [
        ctypes.POINTER(wintypes.FILETIME)
    ] * 4
    api.GetProcessTimes.restype = wintypes.BOOL
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    api.TerminateProcess.restype = wintypes.BOOL
    return api


def _win_birth(api: Any, handle: int) -> int:
    times = [wintypes.FILETIME() for _ in range(4)]
    assert api.GetProcessTimes(handle, *(ctypes.byref(t) for t in times))
    return int((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)


def _win_birth_token(api: Any, handle: int) -> str:
    return f"windows:{_win_birth(api, handle)}"


def _pin_recorded_process(
    api: Any,
    record: dict[str, str],
    *,
    birth_reader: Any = _win_birth_token,
) -> int | None:
    """Open a process handle only when observed PID birth matches the custody record."""
    expected_pid = int(record["pid"])
    expected_birth = record["birth"]
    raw_handle = api.OpenProcess(0x00100000 | 0x1000 | 0x0001, False, expected_pid)
    if not raw_handle:
        return None
    candidate = int(raw_handle)
    try:
        observed_birth = str(birth_reader(api, candidate))
    except BaseException:
        api.CloseHandle(candidate)
        raise
    if observed_birth != expected_birth:
        api.CloseHandle(candidate)
        return None
    return candidate


def _wait_file(path: Path, *, seconds: float = 35.0) -> None:
    deadline = time.monotonic() + seconds
    while not path.exists():
        if time.monotonic() >= deadline:
            raise AssertionError(f"fixture handshake timed out: {path.name}")
        time.sleep(0.05)


def _read_json(path: Path) -> dict[str, Any]:
    deadline = time.monotonic() + 2.0
    while True:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            assert isinstance(data, dict)
            return data
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def test_conftest_defaults_no_autostart_to_prevent_temp_root_spawns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Autouse isolation must block accidental local coordinator autostart into tmp_path."""
    assert os.environ.get("AGENT_DISPATCH_NO_AUTOSTART") == "1"
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: False)

    calls: list[dict[str, Any]] = []

    def _record_lazy_start(**kwargs: Any) -> bool:
        calls.append(kwargs)
        return False

    monkeypatch.setattr(main_mod, "_lazy_start_coordinator", _record_lazy_start)
    args = main_mod.build_parser().parse_args(["doctor"])
    main_mod._ensure_local_coordinator(args)
    assert calls == [], "default test isolation must prevent _lazy_start_coordinator calls"

    # Positive control: removing the opt-out reaches _lazy_start_coordinator,
    # proving no unrelated bypass (such as WSL detection) masked the assertion.
    monkeypatch.delenv("AGENT_DISPATCH_NO_AUTOSTART", raising=False)
    main_mod._ensure_local_coordinator(args)
    assert len(calls) == 1


def test_pin_recorded_process_refuses_mismatched_birth_without_terminating() -> None:
    """A recycled PID with a mismatched birth timestamp must be closed without termination."""

    class _FakeKernel:
        def __init__(self) -> None:
            self.opened: list[tuple[int, bool, int]] = []
            self.closed: list[int] = []
            self.terminated: list[tuple[int, int]] = []

        def OpenProcess(self, access: int, inherit: bool, pid: int) -> int:
            self.opened.append((access, inherit, pid))
            return 77

        def CloseHandle(self, handle: int) -> int:
            self.closed.append(handle)
            return 1

        def TerminateProcess(self, handle: int, code: int) -> int:
            self.terminated.append((handle, code))
            return 1

    fake_api = _FakeKernel()
    pinned = _pin_recorded_process(
        fake_api,
        {"pid": "4321", "birth": "windows:111111"},
        birth_reader=lambda _api, _handle: "windows:999999",
    )
    assert pinned is None
    assert fake_api.opened == [(0x00100000 | 0x1000 | 0x0001, False, 4321)]
    assert fake_api.closed == [77]
    assert fake_api.terminated == []

    # Failed OpenProcess (returns None under wintypes.HANDLE) returns None cleanly.
    class _FailedOpenKernel:
        def OpenProcess(self, _access: int, _inherit: bool, _pid: int) -> None:
            return None

    assert _pin_recorded_process(_FailedOpenKernel(), {"pid": "4321", "birth": "windows:111111"}) is None


def test_cmd_doctor_repo_unresolved_never_opens_client_even_with_autostart_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unresolved-repo `doctor` must fail fast before `_client()` can autostart a server."""
    monkeypatch.delenv("AGENT_DISPATCH_NO_AUTOSTART", raising=False)

    def _forbid_client(_args: Any) -> Any:
        raise AssertionError("must not open client when repo is unresolved")

    monkeypatch.setattr(main_mod, "_client", _forbid_client)
    monkeypatch.setattr(main_mod, "_scope_repo", lambda _args: None)
    args = main_mod.build_parser().parse_args(["doctor"])
    assert task_query_cli._cmd_doctor(args) == 2


def test_cmd_doctor_task_flag_bypasses_repo_resolution(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`doctor --task <id>` must continue bypassing `_scope_repo()`."""
    from agent_dispatch import doctor

    class _TaskClient:
        def __enter__(self) -> _TaskClient:
            return self

        def __exit__(self, *_exc: object) -> Literal[False]:
            return False

        def get(self, task_id: str) -> dict[str, Any]:
            return {
                "id": task_id,
                "status": "started",
                "owner": "headless-x",
                "lease_expires_at": None,
                "activity": None,
                "spawn_reservation": {"worktree": "wt-1", "key": "dispatch-task:t-1:1"},
            }

    def _forbid_scope_repo(_args: Any) -> str | None:
        raise AssertionError("--task must bypass repo resolution")

    monkeypatch.setattr(main_mod, "_scope_repo", _forbid_scope_repo)
    monkeypatch.setattr(main_mod, "_client", lambda _args: _TaskClient())
    monkeypatch.setattr(doctor, "resolve_worktree", lambda _wt, **_kw: {"status": "finalized"})
    args = main_mod.build_parser().parse_args(["doctor", "--task", "t-1"])
    assert task_query_cli._cmd_doctor(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["examined"] == 1
    assert payload["diagnoses"][0]["verdict"] == "orphaned_worktree_gone"


def _bounded_daemon_script(ready_path: Path, stop_path: Path) -> str:
    return (
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "from agent_procutil.daemon_instances import admit_daemon_instance\n"
        f"ready = Path({str(ready_path)!r})\n"
        f"stop = Path({str(stop_path)!r})\n"
        "with admit_daemon_instance('agent-dispatch', source=__file__, purpose='production') as guard:\n"
        "    assert guard is not None\n"
        "    tmp = ready.with_suffix('.tmp')\n"
        "    tmp.write_text(json.dumps({'pid': os.getpid(), 'instance_id': guard.receipt.instance_id}), encoding='utf-8')\n"
        "    tmp.replace(ready)\n"
        "    deadline = time.monotonic() + 60.0\n"
        "    while not stop.exists() and time.monotonic() < deadline:\n"
        "        time.sleep(0.05)\n"
    )


def _abrupt_launcher_script(
    *,
    runtime_root: Path,
    registry_root: Path,
    ready_path: Path,
    launcher_done_path: Path,
    daemon_script: Path,
    ttl_seconds: float,
    max_lifetime_seconds: float,
) -> str:
    return (
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "from agent_dispatch import procutil\n"
        "from agent_procutil.daemon_instances import DaemonLeasePolicy, daemon_test_lifecycle\n"
        f"runtime_root = Path({str(runtime_root)!r})\n"
        f"registry_root = Path({str(registry_root)!r})\n"
        f"ready_path = Path({str(ready_path)!r})\n"
        f"launcher_done = Path({str(launcher_done_path)!r})\n"
        f"daemon_script = Path({str(daemon_script)!r})\n"
        "os.environ['AGENT_DISPATCH_INSTALL_DIR'] = str(runtime_root)\n"
        f"cm = daemon_test_lifecycle(owner='abrupt-launcher-fixture', registry_root=registry_root, lease=DaemonLeasePolicy(ttl_seconds={ttl_seconds!r}, max_lifetime_seconds={max_lifetime_seconds!r}))\n"
        "ctx_env = cm.__enter__()\n"
        "child_env = dict(os.environ)\n"
        "child_env.update(ctx_env)\n"
        "child_env['AGENT_DISPATCH_INSTALL_DIR'] = str(runtime_root)\n"
        "child_env.pop('COPILOT_EXTENSIONS_TEST_CONTAINED', None)\n"
        "procutil.spawn_dispatch_daemon([sys.executable, str(daemon_script)], log_name='abrupt-daemon.log', env=child_env, console_children=False)\n"
        "deadline = time.monotonic() + 20.0\n"
        "while not ready_path.exists():\n"
        "    if time.monotonic() >= deadline:\n"
        "        raise SystemExit('daemon never reached admission')\n"
        "    time.sleep(0.05)\n"
        "tmp = launcher_done.with_suffix('.tmp')\n"
        "tmp.write_text(json.dumps({'launcher_pid': os.getpid()}), encoding='utf-8')\n"
        "tmp.replace(launcher_done)\n"
        "os._exit(0)\n"
    )


@pytest.mark.skipif(os.name != "nt", reason="native Windows temporary-root custody regression")
def test_windows_bounded_temp_root_daemon_settles_on_normal_teardown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded spawn_dispatch_daemon under daemon_test_lifecycle records custody and settles on teardown."""
    runtime_root = tmp_path / "temp-install"
    registry_root = tmp_path / "daemon-registry"
    runtime_root.mkdir()
    ready_path = runtime_root / "ready.json"
    stop_path = runtime_root / "stop.flag"
    daemon_script = tmp_path / "bounded_daemon.py"
    daemon_script.write_text(_bounded_daemon_script(ready_path, stop_path), encoding="utf-8")

    monkeypatch.setenv("AGENT_DISPATCH_INSTALL_DIR", str(runtime_root))
    api = _win_kernel()
    handle: int | None = None
    cleanup_results: list[InstanceCleanupResult] = []
    try:
        with daemon_test_lifecycle(
            owner="temp-root-normal-teardown",
            registry_root=registry_root,
            lease=DaemonLeasePolicy(ttl_seconds=30.0, max_lifetime_seconds=60.0),
            cleanup_results=cleanup_results,
        ) as ctx_env:
            child_env = dict(os.environ)
            child_env.update(ctx_env)
            child_env["AGENT_DISPATCH_INSTALL_DIR"] = str(runtime_root)
            procutil.spawn_dispatch_daemon(
                [sys.executable, str(daemon_script)],
                log_name="bounded-daemon.log",
                env=child_env,
                console_children=False,
            )
            _wait_file(ready_path, seconds=35.0)
            ready = _read_json(ready_path)
            rows = inspect_instances(registry_root)
            matching = [row for row in rows if row.get("instance_id") == ready["instance_id"]]
            assert len(matching) == 1
            assert matching[0]["purpose"] == "unattended-test"
            assert matching[0]["owner"] == "temp-root-normal-teardown"
            assert int(matching[0]["pid"]) == int(ready["pid"])
            handle = _pin_recorded_process(api, matching[0])
            assert handle is not None, f"could not identity-pin spawned test daemon {matching[0]}"

        assert handle is not None
        assert api.WaitForSingleObject(handle, 10_000) == 0, "bounded temp-root daemon survived lifecycle teardown"
        assert cleanup_results, "lifecycle teardown must report cleanup outcomes"
        assert all(item.status == "settled" for item in cleanup_results), cleanup_results
    finally:
        stop_path.write_text("stop", encoding="utf-8")
        if handle:
            if api.WaitForSingleObject(handle, 0) != 0:
                api.TerminateProcess(handle, 1)
                api.WaitForSingleObject(handle, 5_000)
            api.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="native Windows abrupt-exit lease expiry regression")
def test_windows_bounded_temp_root_daemon_retires_after_abrupt_launcher_exit(
    tmp_path: Path,
) -> None:
    """When a bounded launcher disappears abruptly without teardown, lease expiry retires the daemon."""
    runtime_root = tmp_path / "abrupt-install"
    registry_root = tmp_path / "abrupt-registry"
    runtime_root.mkdir()
    ready_path = runtime_root / "ready.json"
    stop_path = runtime_root / "stop.flag"
    launcher_done = runtime_root / "launcher-done.json"
    daemon_script = tmp_path / "bounded_daemon.py"
    daemon_script.write_text(_bounded_daemon_script(ready_path, stop_path), encoding="utf-8")
    launcher_script = tmp_path / "abrupt_launcher.py"
    launcher_script.write_text(
        _abrupt_launcher_script(
            runtime_root=runtime_root,
            registry_root=registry_root,
            ready_path=ready_path,
            launcher_done_path=launcher_done,
            daemon_script=daemon_script,
            ttl_seconds=3.0,
            max_lifetime_seconds=15.0,
        ),
        encoding="utf-8",
    )

    launcher_env = dict(os.environ)
    launcher_env.pop("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT", None)
    launcher_env.pop("COPILOT_EXTENSIONS_TEST_CONTAINED", None)
    launcher_env.pop("PYTEST_CURRENT_TEST", None)
    launcher_env["AGENT_DISPATCH_INSTALL_DIR"] = str(runtime_root)

    api = _win_kernel()
    handle: int | None = None
    launcher: subprocess.Popen[str] | None = None
    try:
        launcher = subprocess.Popen(
            [sys.executable, str(launcher_script)],
            env=launcher_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _wait_file(ready_path, seconds=35.0)
        ready = _read_json(ready_path)
        rows = inspect_instances(registry_root)
        matching = [row for row in rows if row.get("instance_id") == ready["instance_id"]]
        assert len(matching) == 1
        assert matching[0]["purpose"] == "unattended-test"
        assert matching[0]["owner"] == "abrupt-launcher-fixture"
        assert int(matching[0]["pid"]) == int(ready["pid"])
        handle = _pin_recorded_process(api, matching[0])
        assert handle is not None, f"could not identity-pin daemon {matching[0]}"
        expected_birth = matching[0]["birth"]

        stdout, stderr = launcher.communicate(timeout=20)
        assert launcher.returncode == 0, f"launcher failed: stdout={stdout!r} stderr={stderr!r}"
        assert launcher_done.exists()

        # Wait for the daemon to self-retire on lease expiry WITHOUT observer termination.
        assert api.WaitForSingleObject(handle, 25_000) == 0, (
            "bounded temp-root daemon survived past lease expiry after abrupt launcher exit"
        )
        assert _win_birth_token(api, handle) == expected_birth

        receipt = DaemonInstanceReceipt(ready["instance_id"], registry_root)
        outcome = cleanup_instance(receipt, terminate=False)
        assert outcome.status == "settled", outcome
    finally:
        stop_path.write_text("stop", encoding="utf-8")
        if launcher is not None and launcher.poll() is None:
            launcher.terminate()
            try:
                launcher.wait(timeout=5)
            except subprocess.TimeoutExpired:
                launcher.kill()
                launcher.wait(timeout=5)
        if handle:
            if api.WaitForSingleObject(handle, 0) != 0:
                api.TerminateProcess(handle, 1)
                api.WaitForSingleObject(handle, 5_000)
            api.CloseHandle(handle)
