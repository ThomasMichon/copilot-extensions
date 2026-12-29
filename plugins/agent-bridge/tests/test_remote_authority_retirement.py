"""Crash recovery of the exact descriptor-bound far-side capture."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shlex
from typing import Any

import pytest

from agent_remote_driver.session_host.host_state import write_host_state
from agent_bridge.session_host.authority_retirement import clear_authority_command
from agent_bridge.session_host.remote_stop import StopVerdict, remote_stop_command
from test_hosted_remote_stop import NONCE, _Host, _run, linux_only

pytestmark = [
    linux_only,
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("process"),
    pytest.mark.effect("network"),
]

_RENAME = "os.rename(self.leaf, capture, src_dir_fd=self.fd, dst_dir_fd=self.fd)"


@pytest.fixture
def authority_launch(tmp_path: Path) -> Iterator[_Host]:
    directory = tmp_path / "private-authority"
    directory.mkdir(mode=0o700)
    launch = _Host(directory)
    try:
        yield launch
    finally:
        launch.close()


def _stop_script(launch: _Host) -> str:
    command = remote_stop_command(
        str(launch.state), "s1", NONCE, retire_authority=True,
    )
    return shlex.split(command)[4]


def _run_script(script: str) -> StopVerdict:
    return _run(f"python3 -I -S -c {shlex.quote(script)}")


@pytest.mark.parametrize("successor", [False, True])
def test_retry_after_rename_finds_the_original_capture_without_using_fallback_pids(
    authority_launch: _Host, successor: bool,
) -> None:
    launch = authority_launch
    script = _stop_script(launch)
    assert script.count(_RENAME) == 1
    interrupted = script.replace(_RENAME, _RENAME + "\n            os._exit(71)")
    assert _run_script(interrupted) == StopVerdict(False, "stop command failed")
    assert not launch.state.exists()
    launch.process.wait(timeout=5)
    receipts = list(launch.state.parent.glob(".retire-*.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_bytes())
    capture = launch.state.parent / receipt["capture"]
    assert capture.is_file() and json.loads(capture.read_bytes())["nonce"] == NONCE
    assert NONCE not in receipts[0].read_text(encoding="utf-8")

    if successor:
        launch.write(nonce="fixture-successor")
        launch.state.chmod(0o600)
        expected_bytes = launch.state.read_bytes()
    result = launch.stop(retire=True, pids=())
    assert result == StopVerdict(True, "host exited", "superseded" if successor else "retired")
    assert not capture.exists() and not receipts[0].exists()
    if successor:
        assert launch.state.read_bytes() == expected_bytes
    else:
        assert not launch.state.exists()
    assert launch.noted() == ["attach", "terminate"]


def test_foreign_capture_and_successor_both_remain_when_restore_would_replace(
    authority_launch: _Host,
) -> None:
    launch = authority_launch
    directory = launch.state.parent
    incoming = directory / "raced"
    incoming.write_text(json.dumps({**launch.authority, "nonce": "fixture-raced"}), encoding="utf-8")
    successor = directory / "next"
    successor.write_text(json.dumps({**launch.authority, "nonce": "fixture-next"}), encoding="utf-8")
    incoming.chmod(0o600)
    successor.chmod(0o600)
    next_bytes, raced_bytes = successor.read_bytes(), incoming.read_bytes()
    script = _stop_script(launch)
    intervention = (
        f"os.rename({incoming.name!r}, self.leaf, src_dir_fd=self.fd, dst_dir_fd=self.fd)\n"
        f"            {_RENAME}\n"
        f"            os.rename({successor.name!r}, self.leaf, src_dir_fd=self.fd, dst_dir_fd=self.fd)\n"
        "            os._exit(71)"
    )
    assert _run_script(script.replace(_RENAME, intervention)) == StopVerdict(False, "stop command failed")
    assert launch.stop(retire=True, pids=()) == StopVerdict(
        False, "authority retirement failed", "failed",
    )
    [capture] = directory.glob(".capture-*")
    assert capture.read_bytes() == raced_bytes and launch.state.read_bytes() == next_bytes
    assert len(list(directory.glob(".retire-*.json"))) == 1
    assert launch.noted() == ["attach", "terminate"]


def test_retirement_refuses_a_symlinked_authority_directory(
    authority_launch: _Host, tmp_path: Path,
) -> None:
    launch = authority_launch
    alias = tmp_path / "alias"
    alias.symlink_to(launch.state.parent, target_is_directory=True)
    original = launch.state.read_bytes()
    assert launch.stop(retire=True, path=str(alias / launch.state.name)) == StopVerdict(
        False, "authority retirement failed", "failed",
    )
    assert launch.state.read_bytes() == original and not launch.noted()


def test_resume_reestablishes_receipt_durability_before_capture(authority_launch: _Host) -> None:
    launch = authority_launch
    script = _stop_script(launch)
    publish_sync = "self.receipt_name = self.journal\n        os.fsync(self.fd)"
    resume_sync = "self._same_receipt()\n        os.fsync(self.receipt_fd)"
    assert script.count(publish_sync) == script.count(resume_sync) == 1
    original = launch.state.read_bytes()
    for lost_sync in (
        script.replace(publish_sync, "os._exit(71)"),
        script.replace(resume_sync, "self._same_receipt()\n        os._exit(71)"),
    ):
        assert _run_script(lost_sync) == StopVerdict(False, "stop command failed")
        assert launch.state.read_bytes() == original
        assert not list(launch.state.parent.glob(".capture-*"))
        assert len(list(launch.state.parent.glob(".retire-*.json"))) == 1
    assert launch.stop(retire=True, pids=()) == StopVerdict(True, "host exited", "retired")
    assert launch.noted() == ["attach", "terminate"]


def test_retry_after_completion_published_without_a_reply(authority_launch: _Host) -> None:
    launch = authority_launch
    script = _stop_script(launch)
    checkpoint = "return outcome\n"
    assert script.count(checkpoint) == 1
    assert _run_script(script.replace(checkpoint, "os._exit(71)\n")) == StopVerdict(
        False, "stop command failed",
    )
    assert not launch.state.exists() and not list(launch.state.parent.glob(".capture-*"))
    [receipt] = launch.state.parent.glob(".retire-*.done")
    assert launch.stop(retire=True, pids=()) == StopVerdict(True, "host exited", "absent")
    assert receipt.is_file()
    args = shlex.split(clear_authority_command(str(launch.state)))
    assert subprocess.run([sys.executable, *args[1:]], capture_output=True, timeout=5).returncode == 0
    assert not receipt.exists() and launch.noted() == ["attach", "terminate"]


def test_retirement_reloads_receipt_created_during_exit_verification(authority_launch: _Host) -> None:
    launch = authority_launch
    script = _stop_script(launch)
    concurrent_capture = script.replace(_RENAME, _RENAME + "\n            os._exit(71)")
    call = "authority = keeper.retire(identity)"
    assert script.count(call) == 1
    intervention = (
        f"__import__('subprocess').run([sys.executable, '-I', '-S', '-c', {concurrent_capture!r}], timeout=5)"
        "\n        " + call
    )
    assert _run_script(script.replace(call, intervention)) == StopVerdict(True, "host exited", "retired")
    assert not launch.state.exists() and not list(launch.state.parent.glob(".capture-*"))
    assert len(list(launch.state.parent.glob(".retire-*.done"))) == 1


def test_publication_does_not_follow_a_replaced_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = tmp_path / "catalogue"
    moved = tmp_path / "held"
    state = original / "authority.json"
    real_dump = json.dump

    def swap(*args: Any, **kwargs: Any) -> None:
        real_dump(*args, **kwargs)
        original.rename(moved)
        original.mkdir()
        state.write_text("successor-owned", encoding="utf-8")

    monkeypatch.setattr(json, "dump", swap)
    with pytest.raises(OSError, match="directory changed"):
        write_host_state(state, {"state": "fixture"})
    assert state.read_text(encoding="utf-8") == "successor-owned"
    assert list(moved.iterdir()) == []


@pytest.mark.parametrize("partial", [False, True])
def test_interrupted_staging_does_not_publish_a_canonical_receipt(
    authority_launch: _Host, partial: bool,
) -> None:
    launch = authority_launch
    script = _stop_script(launch)
    point = 'raw = json.dumps(self.intent, separators=(",", ":")).encode()'
    assert script.count(point) == 1
    stop = "\n        os.write(self.receipt_fd, raw[:12])" if partial else ""
    original = launch.state.read_bytes()
    assert _run_script(script.replace(point, point + stop + "\n        os._exit(71)")) == StopVerdict(
        False, "stop command failed",
    )
    assert launch.state.read_bytes() == original
    assert not list(launch.state.parent.glob(".retire-*.json"))
    [staged] = launch.state.parent.glob(".retire-*.part")
    assert staged.stat().st_size == (12 if partial else 0)
    assert launch.stop(retire=True, pids=()) == StopVerdict(True, "host exited", "retired")
    assert not staged.exists() and not launch.state.exists()
    assert launch.noted() == ["attach", "terminate"]


def test_reset_does_not_clear_authority_under_a_swapped_parent(
    authority_launch: _Host, tmp_path: Path,
) -> None:
    launch = authority_launch
    parent = launch.state.parent
    moved = tmp_path / "held"
    original = launch.state.read_bytes()
    args = shlex.split(clear_authority_command(str(launch.state)))
    point = "receipts = [name for name in os.listdir(fd) if name.startswith(prefix)]"
    assert args[4].count(point) == 1
    args[4] = args[4].replace(point, point + (
        f"\n    os.rename({str(parent)!r}, {str(moved)!r})"
        f"\n    os.mkdir({str(parent)!r}, 0o700)"
        "\n    with open(path, 'wb') as successor:"
        "\n        successor.write(b'fixture successor')"
    ))
    result = subprocess.run([sys.executable, *args[1:]], capture_output=True, timeout=5)
    assert result.returncode == 1
    assert launch.state.read_bytes() == b"fixture successor"
    assert (moved / launch.state.name).read_bytes() == original


def test_launch_reset_publication_and_retirement_share_directory_exclusion(
    authority_launch: _Host,
) -> None:
    import os
    if sys.platform != "linux":
        pytest.skip("directory flock requires Linux")
    import fcntl

    launch = authority_launch
    original = launch.state.read_bytes()
    replacement = {**launch.authority, "nonce": "fixture-next"}
    clear = shlex.split(clear_authority_command(str(launch.state)))
    fd = os.open(launch.state.parent, os.O_RDONLY | os.O_DIRECTORY)
    with ThreadPoolExecutor(max_workers=1) as writer:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            launch.kill()
            reset = subprocess.run([sys.executable, *clear[1:]], capture_output=True, timeout=5)
            assert reset.returncode == 1 and launch.state.read_bytes() == original
            assert launch.stop(retire=True, pids=()) == StopVerdict(
                False, "authority retirement failed", "failed",
            )
            publication = writer.submit(write_host_state, launch.state, replacement)
            with pytest.raises(BlockingIOError):
                publication.result(timeout=1)
            assert launch.state.read_bytes() == original
        finally:
            os.close(fd)
        assert writer.submit(write_host_state, launch.state, replacement).result(timeout=1)
        assert json.loads(launch.state.read_bytes()) == replacement


def test_brief_catalogue_contention_does_not_fail_another_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    if sys.platform != "linux":
        pytest.skip("directory flock requires Linux")
    import fcntl

    second = tmp_path / "second.json"
    touched = threading.Event()
    real_sleep = time.sleep

    def retry(seconds: float) -> None:
        touched.set()
        real_sleep(seconds)

    monkeypatch.setattr("agent_remote_driver.session_host.host_state.time.sleep", retry)
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    with ThreadPoolExecutor(max_workers=1) as writer:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            job = writer.submit(write_host_state, second, {"state": "fixture"})
            assert touched.wait(.10) and not second.exists()
        finally:
            os.close(fd)
        assert job.result(timeout=1)
    assert json.loads(second.read_bytes()) == {"state": "fixture"}
