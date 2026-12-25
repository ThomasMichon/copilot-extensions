"""Native Linux historical-source exchange and interruption qualification."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from agent_procutil import no_window_kwargs
from single_instance_lease import AlreadyRunningError
from test_watch_historical_sealing import _RELEASES, _REVISIONS, _snapshot

from agent_pull_requests.watch_storage import watch_state_paths
from agent_pull_requests.watch_writer import WatchWriter

pytestmark = [
    pytest.mark.contract("agent_pull_requests.watch.writer_handoff"),
    pytest.mark.skipif(
        not sys.platform.startswith("linux"),
        reason="native Linux exchange qualification",
    ),
]

_LINUX_HISTORICAL = r"""
import json, os, sys
from pathlib import Path
snapshot, root, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path[:0] = [str(snapshot / part) for part in json.loads(sys.argv[4])]
os.environ["AGENT_PULL_REQUESTS_HOME"] = str(root)
def offline(event, args):
    if event in ("subprocess.Popen", "os.system", "socket.bind", "socket.connect"):
        raise AssertionError("historical admission fixture must remain effect-free")
sys.addaudithook(offline)
from agent_pull_requests import __main__ as cli, watch_daemon
from single_instance_lease import AlreadyRunningError, SingleInstance, lease as native
def closure():
    prefixes = ("agent_pull_requests", "agent_procutil", "single_instance_lease",
                "work_coalescing_singleton", "zdd")
    loaded = {}
    for name, module in list(sys.modules.items()):
        if not any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes):
            continue
        path = Path(module.__file__).resolve()
        loaded[name] = str(path.relative_to(snapshot))
    for required in prefixes[:4]:
        assert required in loaded
    return loaded
if mode == "delayed":
    opened = {}
    original_open = native.os.open
    def delayed(path, *args, **kwargs):
        descriptor = original_open(path, *args, **kwargs)
        if Path(path) == root / "agent-pull-requests-watch.lock":
            info = os.fstat(descriptor)
            opened["identity"] = [info.st_dev, info.st_ino]
            marker_tmp = root / "historical-opened.tmp"
            marker_tmp.write_text("opened", encoding="ascii")
            os.replace(marker_tmp, root / "historical-opened")
            assert sys.stdin.readline() == "acquire\n"
        return descriptor
    native.os.open = delayed
    owner = SingleInstance(root, service="agent-pull-requests-watch")
    owner.acquire()
    try:
        (root / "watch-subscriptions.json").write_bytes(b" [ ] \n")
        acq_tmp = root / "historical-acquired.tmp"
        acq_tmp.write_text("held", encoding="ascii")
        os.replace(acq_tmp, root / "historical-acquired")
        assert sys.stdin.readline() == "release\n"
        print(json.dumps(dict(mode=mode, held=owner.held, identity=opened["identity"],
                              loaded=closure(), version=cli.__version__)), flush=True)
    finally:
        owner.release()
elif mode == "cold-contender":
    owner = SingleInstance(root, service="agent-pull-requests-watch")
    try:
        owner.acquire()
    except AlreadyRunningError:
        outcome = "already_running"
    except IsADirectoryError:
        outcome = "is_directory"
    else:
        owner.release()
        raise AssertionError("cold historical contender unexpectedly acquired lease")
    print(json.dumps(dict(mode=mode, outcome=outcome, loaded=closure(),
                          version=cli.__version__)), flush=True)
else:
    assert mode == "cold-cli"
    refused = []
    for operation in ("serve", "restart"):
        try:
            cli.main([operation])
        except IsADirectoryError as error:
            assert Path(error.filename) == root / "agent-pull-requests-watch.lock"
            refused.append(operation)
        else:
            raise AssertionError("historical startup admitted after Linux barrier exchange")
    print(json.dumps(dict(mode=mode, refused=refused, loaded=closure(),
                          version=cli.__version__)), flush=True)
"""

_LINUX_CUT_CONTROLLER = r"""
import json, os, sys
from pathlib import Path
from agent_pull_requests import watch_sealing
from agent_pull_requests.watch_storage import watch_state_paths
from agent_pull_requests.watch_writer import WatchWriter

root, cut_stage = Path(sys.argv[1]), sys.argv[2]
def forbidden(*args):
    raise AssertionError("sealing must not fetch or notify")
owner = WatchWriter(root=root, authorize=lambda _: None, fetch=forbidden, notify=forbidden)
owner.adopt(timeout=3)
prepared = owner.prepare_state_transition(timeout=3)
marker_tmp = root / "controller-prepared.tmp"
marker_tmp.write_text(json.dumps(prepared["lease"]), encoding="ascii")
os.replace(marker_tmp, root / "controller-prepared")
assert sys.stdin.readline() == "proceed\n"

real_backend = watch_sealing._exchange_backend
def wrapped_backend():
    real_exchange = real_backend()
    def exchange(first, second):
        if cut_stage == "before-exchange":
            os._exit(73)
        real_exchange(first, second)
        if cut_stage == "after-exchange":
            os._exit(73)
    return exchange
watch_sealing._exchange_backend = wrapped_backend
owner.seal_state_transition(timeout=3)
raise AssertionError("cut controller did not exit at requested stage")
"""


def _historical_command(snapshot: Path, root: Path, mode: str, roots: list[str]) -> list[str]:
    return [
        sys.executable, "-I", "-S", "-B", "-c", _LINUX_HISTORICAL,
        str(snapshot), str(root), mode, json.dumps(roots),
    ]


def _wait_marker(child: subprocess.Popen[str], marker: Path, label: str) -> None:
    deadline = time.monotonic() + 8
    while not marker.exists():
        if child.poll() is not None:
            output, errors = child.communicate(timeout=2)
            pytest.fail(f"{label} exited before {marker.name}: {output}{errors}")
        assert time.monotonic() < deadline, f"{label} timed out waiting for {marker.name}"
        time.sleep(0.01)


@pytest.mark.parametrize("revision", _REVISIONS)
@pytest.mark.parametrize("cut_stage", ["before-exchange", "after-exchange"])
def test_complete_historical_source_posix_exchange_delayed_and_cold_callers(
    tmp_path: Path, revision: str, cut_stage: str,
) -> None:
    snapshot, roots = _snapshot(tmp_path, revision)
    root = tmp_path / "state"
    root.mkdir()
    paths = watch_state_paths(root)
    legacy = b" [] \n"
    paths.legacy_subscriptions.write_bytes(legacy)

    controller = subprocess.Popen(
        [sys.executable, "-B", "-c", _LINUX_CUT_CONTROLLER, str(root), cut_stage],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, **no_window_kwargs(),
    )
    delayed: subprocess.Popen[str] | None = None
    try:
        _wait_marker(controller, root / "controller-prepared", "controller")
        lease_raw = (root / "controller-prepared").read_text(encoding="ascii")
        lease_info: dict[str, int] = json.loads(lease_raw)
        original = (lease_info["device"], lease_info["inode"])

        # Pre-open delayed historical caller before atomic exchange while controller holds flock.
        delayed = subprocess.Popen(
            _historical_command(snapshot, root, "delayed", roots),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, **no_window_kwargs(),
        )
        _wait_marker(delayed, root / "historical-opened", "delayed historical caller")

        # Trigger transition and abrupt exit right before or after RENAME_EXCHANGE.
        assert controller.stdin is not None
        controller.stdin.write("proceed\n")
        controller.stdin.flush()
        out, err = controller.communicate(timeout=10)
        assert controller.returncode == 73, out + err

        # Historical pathname must NEVER be absent on either side of atomic exchange.
        assert os.path.lexists(paths.historical_lock)
        if cut_stage == "before-exchange":
            assert paths.historical_lock.is_file() and paths.retained_lock.is_dir()
            info = paths.historical_lock.lstat()
            assert (info.st_dev, info.st_ino) == original
        else:
            assert paths.historical_lock.is_dir() and paths.retained_lock.is_file()
            info = paths.retained_lock.lstat()
            assert (info.st_dev, info.st_ino) == original
            # Cold historical CLI immediately refuses the installed barrier directory.
            early_cold = subprocess.run(
                _historical_command(snapshot, root, "cold-cli", roots),
                capture_output=True, text=True, timeout=10, **no_window_kwargs(),
            )
            assert early_cold.returncode == 0, early_cold.stdout + early_cold.stderr
            assert json.loads(early_cold.stdout)["refused"] == ["serve", "restart"]

        # Delayed historical caller resumes and acquires the exact original inode.
        assert delayed.stdin is not None
        delayed.stdin.write("acquire\n")
        delayed.stdin.flush()
        _wait_marker(delayed, root / "historical-acquired", "delayed historical acquire")

        # While delayed historical writer holds the original inode, no second writer can enter.
        cold_contender = subprocess.run(
            _historical_command(snapshot, root, "cold-contender", roots),
            capture_output=True, text=True, timeout=10, **no_window_kwargs(),
        )
        assert cold_contender.returncode == 0, cold_contender.stdout + cold_contender.stderr
        expected_cold = "already_running" if cut_stage == "before-exchange" else "is_directory"
        assert json.loads(cold_contender.stdout)["outcome"] == expected_cold

        blocked_recovery = WatchWriter(
            root=root, authorize=lambda _: None,
            fetch=lambda *_: pytest.fail("recovery must not fetch"),
            notify=lambda *_: pytest.fail("recovery must not notify"),
        )
        try:
            with pytest.raises(AlreadyRunningError):
                blocked_recovery.seal_state_transition(timeout=3)
            assert not blocked_recovery.writer_held
        finally:
            blocked_recovery.close(timeout=3)

        # Delayed historical writer releases normally.
        delayed.stdin.write("release\n")
        delayed.stdin.flush()
        delayed_out, delayed_err = delayed.communicate(timeout=10)
        assert delayed.returncode == 0, delayed_out + delayed_err
        delayed_receipt: dict[str, Any] = json.loads(delayed_out)
        assert delayed_receipt["held"] and tuple(delayed_receipt["identity"]) == original
        if revision in _RELEASES:
            assert delayed_receipt["version"] == _RELEASES[revision]

        # Cold recovery now completes sealing on that exact retained original inode.
        recovered = WatchWriter(
            root=root, authorize=lambda _: None,
            fetch=lambda *_: pytest.fail("sealing recovery must not fetch"),
            notify=lambda *_: pytest.fail("sealing recovery must not notify"),
        )
        try:
            sealed = recovered.seal_state_transition(timeout=3)
            assert sealed["phase"] == "sealed-legacy"
            assert (sealed["lease"]["device"], sealed["lease"]["inode"]) == original
            boot = sealed["seal"]["boot"]
            assert isinstance(boot, str) and boot.startswith("linux:")
            assert recovered.writer_held and recovered._lease.lock_path == paths.retained_lock
            assert recovered._lease.held_file_identity() == original
            assert not recovered.read_ready and not recovered.daemon.effects_enabled
            assert paths.historical_lock.is_dir() and paths.retained_lock.is_file()
            assert paths.legacy_subscriptions.read_bytes() == b" [ ] \n"
            assert not paths.isolated_subscriptions.parent.exists()

            # Post-sealing cold historical serve/restart refuse at the directory barrier.
            cold_cli = subprocess.run(
                _historical_command(snapshot, root, "cold-cli", roots),
                capture_output=True, text=True, timeout=10, **no_window_kwargs(),
            )
            assert cold_cli.returncode == 0, cold_cli.stdout + cold_cli.stderr
            cold_receipt: dict[str, Any] = json.loads(cold_cli.stdout)
            assert cold_receipt["refused"] == ["serve", "restart"]
            if revision in _RELEASES:
                assert cold_receipt["version"] == _RELEASES[revision]
            assert "agent_pull_requests.__main__" in cold_receipt["loaded"]
            assert "agent_pull_requests.watch_daemon" in cold_receipt["loaded"]
        finally:
            recovered.close(timeout=3)
    finally:
        for proc in (delayed, controller):
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate(timeout=5)
                proc.__exit__(None, None, None)
