"""Crash recovery of the exact descriptor-bound far-side capture."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
import shlex

import pytest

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
