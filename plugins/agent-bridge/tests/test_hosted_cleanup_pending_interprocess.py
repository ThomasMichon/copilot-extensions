"""Overlapping bridge generations cannot drop each other's cleanup holds.

During a cutover the old and new bridge are separate processes sharing the
hosted cleanup ledger. A generation that has read an entry whose processes all
exited must not remove it after another generation replaced it with a live
survivor; otherwise the survivor's hold is lost and a duplicate relaunch
proceeds. These tests run the two generations as real processes.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_bridge import hosted_cleanup_pending
from agent_bridge.hosted_cleanup_pending import HostedCleanupPendingError

_SESSION = "generation-overlap"

# The sweeping generation reads the exited entry, then lingers between that
# read and its removal until the other generation has started replacing it.
_SWEEPER = """
import json, sys, time
from pathlib import Path
from agent_bridge import hosted_cleanup_pending as ledger

args = json.loads(sys.argv[1])
read_marker, started_marker = Path(args["read"]), Path(args["started"])
real_exited = ledger.exited


def exited(pid, start):
    result = real_exited(pid, start)
    if not read_marker.exists():
        read_marker.touch()
        deadline = time.monotonic() + 20.0
        while not started_marker.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.5)
    return result


ledger.exited = exited
if args["reader"] == "sweep":
    ledger._sweep("another-session")
else:
    ledger.settled(args["session"], 0.0)
"""

_REPLACER = """
import json, sys, time
from pathlib import Path
from zdd.diagnostics import process_start_time
from agent_bridge import hosted_cleanup_pending as ledger

args = json.loads(sys.argv[1])
read_marker, started_marker = Path(args["read"]), Path(args["started"])
deadline = time.monotonic() + 20.0
while not read_marker.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
started_marker.touch()
pid = args["pid"]
ledger.hold(args["session"], args["nonce"], [(pid, process_start_time(pid))], elevated=False)
"""


@pytest.fixture
def survivor() -> Iterator[subprocess.Popen[bytes]]:
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        yield proc
    finally:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(5)


def _exited_entry(nonce: str) -> None:
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait(30)
    hosted_cleanup_pending._write(
        hosted_cleanup_pending._path(_SESSION, nonce),
        {
            "session_id": _SESSION,
            "nonce": nonce,
            "elevated": False,
            "processes": [{"pid": gone.pid, "start": "superseded-launch"}],
            "groups": [],
        },
    )


def _run(script: str, args: dict[str, object]) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", script, json.dumps(args)])


@pytest.mark.parametrize("reader", ["sweep", "settled"])
@pytest.mark.parametrize("nonce", ["same-launch", "next-launch"])
def test_a_generation_keeps_the_survivor_another_recorded(
    reader: str,
    nonce: str,
    tmp_path: Path,
    survivor: subprocess.Popen[bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("agent_bridge.hosted_transport_launch._REAP_GRACE_S", 0.3)
    _exited_entry("same-launch")
    markers = {"read": str(tmp_path / "read"), "started": str(tmp_path / "started")}

    sweeper = _run(_SWEEPER, {**markers, "reader": reader, "session": _SESSION})
    replacer = _run(
        _REPLACER, {**markers, "session": _SESSION, "nonce": nonce, "pid": survivor.pid},
    )
    assert sweeper.wait(60) == 0
    assert replacer.wait(60) == 0

    entry = hosted_cleanup_pending._read(hosted_cleanup_pending._path(_SESSION, nonce))
    assert entry is not None
    assert survivor.pid in [item["pid"] for item in entry["processes"]]
    with pytest.raises(HostedCleanupPendingError):
        hosted_cleanup_pending.require_settled(_SESSION)

    survivor.kill()
    survivor.wait(5)
    hosted_cleanup_pending.require_settled(_SESSION)


def test_a_lock_held_elsewhere_keeps_the_session_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hosted_cleanup_pending, "_LEASE_TIMEOUT_S", 0.2)
    directory = hosted_cleanup_pending._directory()
    directory.mkdir(parents=True, exist_ok=True)
    ready = tmp_path / "held"
    holder = subprocess.Popen([
        sys.executable, "-c",
        "import sys, time\n"
        "from pathlib import Path\n"
        "from single_instance_lease import SingleInstance\n"
        "lease = SingleInstance(sys.argv[1], lock_name=sys.argv[2])\n"
        "lease.acquire()\n"
        "Path(sys.argv[3]).touch()\n"
        "time.sleep(60)\n",
        str(directory), hosted_cleanup_pending._LEASE_NAME, str(ready),
    ])
    try:
        deadline = time.monotonic() + 20.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        assert not hosted_cleanup_pending.settled(_SESSION, 0.0)
        with pytest.raises(HostedCleanupPendingError):
            hosted_cleanup_pending.require_settled(_SESSION)
    finally:
        with contextlib.suppress(OSError):
            holder.kill()
        with contextlib.suppress(Exception):
            holder.wait(5)
    assert hosted_cleanup_pending.settled(_SESSION, 0.0)
