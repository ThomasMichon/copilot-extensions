import asyncio
import json
import signal
import sys
from types import SimpleNamespace
from pathlib import Path
from typing import Any, TYPE_CHECKING, cast

import pytest
from agent_procutil.native_child import NativeChildCleanupError
from agent_procutil.owned_process import run_caller_owned
from single_instance_lease import AlreadyRunningError, SingleInstance

from agent_ssh_service import hosting
from agent_ssh_service.__main__ import main
from agent_ssh_service.config import ServiceConfig


@pytest.mark.parametrize("custody_pending", [False, True])
def test_cli_retains_real_writer_lease_until_original_native_custody_settles(
    config: ServiceConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], custody_pending: bool,
) -> None:
    lease = SingleInstance(str(tmp_path), service="agent-ssh-service")
    contender = SingleInstance(str(tmp_path), service="agent-ssh-service")
    lease.acquire()
    selected = tmp_path / "service.json"
    selected.write_text(json.dumps(config.to_dict()), encoding="utf-8")
    attempts: list[bool]
    waits: list[float]
    attempts, waits = [], []
    sleep = asyncio.sleep

    class Custody:
        def retire(self) -> int:
            attempts.append(True)
            assert lease.held
            with pytest.raises(AlreadyRunningError):
                contender.acquire()
            if len(attempts) <= 3:
                raise NativeChildCleanupError(cast(Any, self))
            return 0

    custody = Custody()
    relay: Any = SimpleNamespace(
        process=SimpleNamespace(returncode=None),
        custody=None if custody_pending else custody,
    )

    async def failed_run(_config: ServiceConfig) -> None:
        previous = {selected_signal: signal.signal(selected_signal, lambda *_: None)
                    for selected_signal in (signal.SIGINT, signal.SIGTERM)}
        raise hosting.UnsettledRelay(relay, lease, previous)

    async def cancelled_wait(delay: float) -> None:
        waits.append(delay)
        if relay.custody is None:
            assert lease.held
            with pytest.raises(AlreadyRunningError):
                contender.acquire()
            relay.custody = custody
        for selected_signal in (signal.SIGINT, signal.SIGTERM):
            cast(Any, signal.getsignal(selected_signal))(selected_signal, None)
        cast(asyncio.Task[Any], asyncio.current_task()).cancel()
        await sleep(0)

    monkeypatch.setattr(hosting, "run", failed_run)
    monkeypatch.setattr(asyncio, "sleep", cancelled_wait)
    try:
        assert main(["--config", str(selected)]) == 1
        assert len(attempts) == 4 and waits == [1] * (4 if custody_pending else 3)
        assert relay.process.returncode == 0 and not lease.held
        contender.acquire()
        assert "foreground custody and writer lease retained" in capsys.readouterr().err
    finally:
        contender.release()
        lease.release()


def test_real_sigterm_at_actual_hosting_restore_keeps_cli_and_writer_custody(
    config: ServiceConfig, tmp_path: Path,
) -> None:
    if TYPE_CHECKING:
        from services.ssh.tests.test_relay import relay_document
    else:
        from test_relay import relay_document

    selected = tmp_path / "signal-service.json"
    selected.write_text(json.dumps(relay_document(config)), encoding="utf-8")
    script = r"""
import asyncio, signal, sys
from types import SimpleNamespace
from single_instance_lease import AlreadyRunningError, SingleInstance
from agent_procutil.native_child import NativeChildCleanupError
from agent_ssh_service import hosting, relay
from agent_ssh_service.__main__ import main

phase = {"unsettled": False, "injected": False, "retirements": 0}
original_term = signal.getsignal(signal.SIGTERM)
real_signal = signal.signal

def observing_signal(number, handler):
    previous = real_signal(number, handler)
    if (number == signal.SIGTERM and phase["unsettled"]
            and phase["retirements"] == 1 and not phase["injected"]):
        phase["injected"] = True
        signal.raise_signal(signal.SIGTERM)
    return previous

signal.signal = observing_signal
hosting.load_service_credentials = lambda **_: SimpleNamespace(access_token=None, proof_key=None)

class Custody:
    def __init__(self, root):
        self.root = root

    def retire(self):
        phase["retirements"] += 1
        contender = SingleInstance(str(self.root), service="agent-ssh-service")
        try:
            contender.acquire()
        except AlreadyRunningError:
            pass
        else:
            contender.release()
            raise AssertionError("writer custody was released before native settlement")
        if phase["retirements"] == 2 and not phase["injected"]:
            phase["injected"] = True
            signal.raise_signal(signal.SIGTERM)
        if phase["retirements"] == 1:
            raise NativeChildCleanupError(self)
        return 0

class Relay:
    def __init__(self, store):
        self.process = SimpleNamespace(returncode=None)
        self.custody = Custody(store.root)

    def reconcile(self):
        pass

    async def run(self, stop, ready):
        ready.set()
        await stop.wait()
        try:
            self.process.returncode = self.custody.retire()
        finally:
            phase["unsettled"] = True

class Connector:
    def __init__(self, **_):
        pass

    async def run(self, stop):
        stop.set()

relay.NativeRelay = Relay
hosting.ServiceConnector = Connector
assert main(["--config", sys.argv[1]]) == 1
assert phase["injected"] and phase["retirements"] == 2
assert signal.getsignal(signal.SIGTERM) == original_term
print("signal-handoff-retained")
"""
    result = run_caller_owned(
        [sys.executable, "-I", "-c", script, str(selected)],
        timeout=20, max_stdout_bytes=4096, max_stderr_bytes=4096,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "signal-handoff-retained"


def test_registration_aware_readiness_file_and_cli_probe(tmp_path: Path) -> None:
    readiness_file = tmp_path / "ssh-readiness.json"
    assert main(["--check-ready", str(readiness_file)]) == 1

    class FakeConnector:
        def __init__(self) -> None:
            self.connected = asyncio.Event()
            self.checked_ready = False
            self.checked_after_disconnect = False

        async def run(self, stop: asyncio.Event) -> None:
            await asyncio.sleep(0.05)
            assert main(["--check-ready", str(readiness_file)]) == 1
            self.connected.set()
            for _ in range(40):
                if main(["--check-ready", str(readiness_file)]) == 0:
                    self.checked_ready = True
                    break
                await asyncio.sleep(0.02)
            self.connected.clear()
            for _ in range(40):
                if main(["--check-ready", str(readiness_file)]) == 1:
                    self.checked_after_disconnect = True
                    break
                await asyncio.sleep(0.05)
            stop.set()

    connector = FakeConnector()
    asyncio.run(
        hosting.registered_lifetime(
            connector,
            None,
            asyncio.Event(),
            readiness_file=readiness_file,
            slot="ssh-main",
            gateway_origin="https://gateway.example",
        )
    )
    assert connector.checked_ready is True
    assert connector.checked_after_disconnect is True
    assert main(["--check-ready", str(readiness_file)]) == 1


def test_stale_pid1_readiness_marker_rejected_across_container_restart_until_reregistered(
    config: ServiceConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time

    readiness_file = tmp_path / "ssh-readiness.json"
    current_pid = os.getpid()
    current_identity = hosting._process_identity(current_pid)
    assert current_identity is not None

    # 1. Simulate an ungraceful container restart: a recent connected=True marker survives in
    # /state whose PID matches the replacement PID (e.g. PID 1), but whose process_start_time
    # belongs to the crashed predecessor process. check_readiness MUST fail closed immediately!
    stale_payload = {
        "schema": hosting._READINESS_SCHEMA,
        "version": hosting._READINESS_VERSION,
        "pid": current_pid,
        "process_start_time": f"{current_identity}-previous-container-incarnation",
        "slot": "ssh-main",
        "gateway_origin": "https://gateway.example",
        "connected": True,
        "updated_at": time.time(),
    }
    readiness_file.write_text(json.dumps(stale_payload), encoding="utf-8")
    assert main(["--check-ready", str(readiness_file)]) == 1

    # A legacy stale marker with no process_start_time MUST also fail closed.
    legacy_payload = {k: v for k, v in stale_payload.items() if k != "process_start_time"}
    readiness_file.write_text(json.dumps(legacy_payload), encoding="utf-8")
    assert main(["--check-ready", str(readiness_file)]) == 1

    # 2. Foreground startup immediately invalidates the retained marker on disk BEFORE Gateway
    # registration completes, and only reports ready after the replacement connects.
    readiness_file.write_text(json.dumps(stale_payload), encoding="utf-8")
    config_file = tmp_path / "service.json"
    config_file.write_text(json.dumps(config.to_dict()), encoding="utf-8")
    observed: dict[str, Any] = {}

    class FakeConnector:
        def __init__(self, **_: Any) -> None:
            self.connected = asyncio.Event()

        async def run(self, stop: asyncio.Event) -> None:
            # Before Gateway registration completes, marker MUST already be invalidated!
            before = json.loads(readiness_file.read_text(encoding="utf-8"))
            observed["before_connected_flag"] = before["connected"]
            observed["before_start_time"] = before["process_start_time"]
            observed["before_check_ready"] = main(["--check-ready", str(readiness_file)])
            self.connected.set()
            for _ in range(40):
                if main(["--check-ready", str(readiness_file)]) == 0:
                    observed["after_check_ready"] = 0
                    break
                await asyncio.sleep(0.02)
            stop.set()

    monkeypatch.setattr(
        hosting,
        "load_service_credentials",
        lambda **_: SimpleNamespace(access_token=None, proof_key=None),
    )
    monkeypatch.setattr(hosting, "ServiceConnector", FakeConnector)
    assert main(["--config", str(config_file), "--readiness-file", str(readiness_file)]) == 0
    assert observed["before_connected_flag"] is False
    assert observed["before_start_time"] == current_identity
    assert observed["before_check_ready"] == 1
    assert observed.get("after_check_ready") == 0
    # After clean shutdown, marker is invalidated again.
    assert main(["--check-ready", str(readiness_file)]) == 1

    # 3. Non-forced startup invalidation must not clobber a marker owned by another live process.
    other_pid = current_pid + 100000
    live_other_payload = {
        "schema": hosting._READINESS_SCHEMA,
        "version": hosting._READINESS_VERSION,
        "pid": other_pid,
        "process_start_time": "live-other-owner-token",
        "slot": "ssh-main",
        "gateway_origin": "https://gateway.example",
        "connected": True,
        "updated_at": time.time(),
    }
    readiness_file.write_text(json.dumps(live_other_payload), encoding="utf-8")
    monkeypatch.setattr(hosting, "pid_alive", lambda pid: pid == other_pid)
    monkeypatch.setattr(
        hosting,
        "_process_identity",
        lambda pid: "live-other-owner-token" if pid == other_pid else current_identity,
    )
    hosting.invalidate_readiness(readiness_file)
    preserved = json.loads(readiness_file.read_text(encoding="utf-8"))
    assert preserved["pid"] == other_pid
    assert preserved["connected"] is True


def test_fresh_state_volume_same_directory_readiness_and_ownership_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time

    from agent_ssh_service.config import SSHServiceError
    from fleet_manager.private_state import private_directory

    if TYPE_CHECKING:
        from services.ssh.tests.conftest import document
    else:
        from conftest import document

    monkeypatch.setattr(
        hosting,
        "load_service_credentials",
        lambda **_: SimpleNamespace(access_token=None, proof_key=None),
    )

    # 1. Fresh empty /state volume with Containerfile's /state/ssh-readiness.json layout
    #    starts cleanly without unowned-service-data-directory, registers, and reports ready.
    state_dir = tmp_path / "state"
    private_directory(state_dir)
    readiness_file = state_dir / "ssh-readiness.json"
    config_file = tmp_path / "ssh-service.json"
    config_file.write_text(json.dumps(document(state_dir)), encoding="utf-8")
    assert not readiness_file.exists()

    observed_fresh: dict[str, Any] = {}

    class FreshConnector:
        def __init__(self, **_: Any) -> None:
            self.connected = asyncio.Event()

        async def run(self, stop: asyncio.Event) -> None:
            before = json.loads(readiness_file.read_text(encoding="utf-8"))
            observed_fresh["before_connected"] = before["connected"]
            observed_fresh["before_ready"] = main(["--check-ready", str(readiness_file)])
            self.connected.set()
            for _ in range(40):
                if main(["--check-ready", str(readiness_file)]) == 0:
                    observed_fresh["after_ready"] = 0
                    break
                await asyncio.sleep(0.02)
            stop.set()

    monkeypatch.setattr(hosting, "ServiceConnector", FreshConnector)
    assert main(["--config", str(config_file), "--readiness-file", str(readiness_file)]) == 0
    assert (state_dir / "directory.sqlite3").is_file()
    assert observed_fresh["before_connected"] is False
    assert observed_fresh["before_ready"] == 1
    assert observed_fresh.get("after_ready") == 0
    assert main(["--check-ready", str(readiness_file)]) == 1

    # 2. Restart on the initialized /state volume with a stale connected=True marker
    #    invalidates it immediately until re-registered.
    current_pid = os.getpid()
    current_identity = hosting._process_identity(current_pid)
    assert current_identity is not None
    stale_marker = {
        "schema": hosting._READINESS_SCHEMA,
        "version": hosting._READINESS_VERSION,
        "pid": current_pid,
        "process_start_time": f"{current_identity}-previous-incarnation",
        "slot": "ssh",
        "gateway_origin": "https://gateway.example.test",
        "connected": True,
        "updated_at": time.time(),
    }
    readiness_file.write_text(json.dumps(stale_marker), encoding="utf-8")
    observed_restart: dict[str, Any] = {}

    class RestartConnector:
        def __init__(self, **_: Any) -> None:
            self.connected = asyncio.Event()

        async def run(self, stop: asyncio.Event) -> None:
            before = json.loads(readiness_file.read_text(encoding="utf-8"))
            observed_restart["before_connected"] = before["connected"]
            observed_restart["before_identity"] = before["process_start_time"]
            observed_restart["before_ready"] = main(["--check-ready", str(readiness_file)])
            self.connected.set()
            for _ in range(40):
                if main(["--check-ready", str(readiness_file)]) == 0:
                    observed_restart["after_ready"] = 0
                    break
                await asyncio.sleep(0.02)
            stop.set()

    monkeypatch.setattr(hosting, "ServiceConnector", RestartConnector)
    assert main(["--config", str(config_file), "--readiness-file", str(readiness_file)]) == 0
    assert observed_restart["before_connected"] is False
    assert observed_restart["before_identity"] == current_identity
    assert observed_restart["before_ready"] == 1
    assert observed_restart.get("after_ready") == 0
    assert main(["--check-ready", str(readiness_file)]) == 1

    # 3. Unrelated foreign file in an uninitialized /state STILL fails with
    #    unowned-service-data-directory and does not create ssh-readiness.json.
    foreign_state = tmp_path / "foreign-state"
    private_directory(foreign_state)
    (foreign_state / "unrelated.txt").write_text("do-not-claim", encoding="utf-8")
    foreign_readiness = foreign_state / "ssh-readiness.json"
    foreign_cfg = ServiceConfig.from_dict(document(foreign_state))
    with pytest.raises(SSHServiceError, match="unowned-service-data-directory"):
        asyncio.run(hosting.run(foreign_cfg, readiness_file=foreign_readiness))
    assert not foreign_readiness.exists()

    foreign_config_file = tmp_path / "foreign-service.json"
    foreign_config_file.write_text(json.dumps(document(foreign_state)), encoding="utf-8")
    assert main(["--config", str(foreign_config_file), "--readiness-file", str(foreign_readiness)]) == 1
    assert not foreign_readiness.exists()

    # 4. A foreign non-readiness file specifically named ssh-readiness.json in an
    #    uninitialized /state is NOT overwritten and STILL fails ownership check.
    spoof_state = tmp_path / "spoof-state"
    private_directory(spoof_state)
    spoof_readiness = spoof_state / "ssh-readiness.json"
    spoof_readiness.write_text('{"unrelated": true}\n', encoding="utf-8")
    spoof_cfg = ServiceConfig.from_dict(document(spoof_state))
    with pytest.raises(SSHServiceError, match="unowned-service-data-directory"):
        asyncio.run(hosting.run(spoof_cfg, readiness_file=spoof_readiness))
    assert spoof_readiness.read_text(encoding="utf-8") == '{"unrelated": true}\n'


def test_passwd_home_separated_from_guarded_data_dir_without_registry_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fleet_manager.private_state import private_directory

    if TYPE_CHECKING:
        from services.ssh.tests.conftest import document
    else:
        from conftest import document

    # Exercise the real daemon-instance registry path without any env override.
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_REGISTRY", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_INSTANCE", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT", raising=False)
    monkeypatch.setattr(
        hosting,
        "load_service_credentials",
        lambda **_: SimpleNamespace(access_token=None, proof_key=None),
    )

    def _point_account_home_to(home_dir: Path) -> None:
        if sys.platform == "win32":
            import ctypes

            def _fake_shgetfolder(
                _hwnd: Any, _csidl: int, _token: Any, _flags: int, buf: Any,
            ) -> int:
                buf.value = str(home_dir / ".local" / "state")
                return 0

            monkeypatch.setattr(
                cast(Any, ctypes).windll,
                "shell32",
                SimpleNamespace(SHGetFolderPathW=_fake_shgetfolder),
            )
        else:
            import pwd

            monkeypatch.setattr(
                pwd,
                "getpwuid",
                lambda _uid: SimpleNamespace(pw_dir=str(home_dir)),
            )

    # 1. Negative proof: when passwd home collides with data_dir=/state (no registry override),
    #    daemon admission creates /state/.local/... before hosting.run(), and the fresh-directory
    #    guard rejects .local as unowned-service-data-directory.
    colliding_state = tmp_path / "colliding-state"
    private_directory(colliding_state)
    _point_account_home_to(colliding_state)
    colliding_cfg = tmp_path / "colliding-ssh-service.json"
    colliding_cfg.write_text(json.dumps(document(colliding_state)), encoding="utf-8")
    colliding_readiness = colliding_state / "ssh-readiness.json"
    assert main(["--config", str(colliding_cfg), "--readiness-file", str(colliding_readiness)]) == 1
    assert (
        colliding_state / ".local" / "state" / "copilot-extensions" / "daemon-instances"
    ).is_dir()
    assert not (colliding_state / "directory.sqlite3").exists()

    # 2. Containerfile layout: fresh empty /state volume with passwd home=/state/home and
    #    CMD --data-dir /state/data --readiness-file /state/ssh-readiness.json (even when the
    #    config file itself names /state) registers cleanly without any registry override.
    state_dir = tmp_path / "state"
    private_directory(state_dir)
    home_dir = state_dir / "home"
    data_dir = state_dir / "data"
    readiness_file = state_dir / "ssh-readiness.json"
    _point_account_home_to(home_dir)
    config_file = tmp_path / "ssh-service.json"
    config_file.write_text(json.dumps(document(state_dir)), encoding="utf-8")

    observed: dict[str, Any] = {}

    class SeparatedConnector:
        def __init__(self, **_: Any) -> None:
            self.connected = asyncio.Event()

        async def run(self, stop: asyncio.Event) -> None:
            observed["before_ready"] = main(["--check-ready", str(readiness_file)])
            self.connected.set()
            for _ in range(40):
                if main(["--check-ready", str(readiness_file)]) == 0:
                    observed["after_ready"] = 0
                    break
                await asyncio.sleep(0.02)
            stop.set()

    monkeypatch.setattr(hosting, "ServiceConnector", SeparatedConnector)
    assert (
        main([
            "--config", str(config_file),
            "--data-dir", str(data_dir),
            "--readiness-file", str(readiness_file),
        ])
        == 0
    )
    registry_dir = home_dir / ".local" / "state" / "copilot-extensions" / "daemon-instances"
    assert registry_dir.is_dir()
    assert list(registry_dir.glob("*.instance"))
    assert (data_dir / "directory.sqlite3").is_file()
    assert not (data_dir / ".local").exists()
    assert observed["before_ready"] == 1
    assert observed.get("after_ready") == 0
    assert main(["--check-ready", str(readiness_file)]) == 1


def test_windows_readiness_sharing_violation_retries_and_cleans_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows sharing violations (winerror 5/32) during rename return False and clean up temp files."""
    import os

    readiness_file = tmp_path / "ssh-readiness.json"
    assert hosting._write_readiness(
        readiness_file, slot="ssh", gateway_origin="https://gateway.example", connected=True
    ) is True
    prior_content = readiness_file.read_text(encoding="utf-8")

    class _WinSharingError(PermissionError):
        winerror = 32

    def _fail_replace(_src: object, _dst: object) -> None:
        raise _WinSharingError(13, "sharing violation")

    fake_os = SimpleNamespace(
        name="nt",
        getpid=os.getpid,
        replace=_fail_replace,
    )
    monkeypatch.setattr(hosting, "os", fake_os)
    assert hosting._write_readiness(
        readiness_file, slot="ssh", gateway_origin="https://gateway.example", connected=True
    ) is False
    # Prior marker remains intact and no orphan .tmp file is left behind.
    assert readiness_file.read_text(encoding="utf-8") == prior_content
    assert list(tmp_path.glob("*.tmp")) == []
    assert os.path.isfile(readiness_file)




