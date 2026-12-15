"""Ordinary routing consumers under real cross-process native contention."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from zdd import routing


_HOLDER = """
import sys
import time
from pathlib import Path
from zdd import routing

root = Path(sys.argv[1])
with routing.routing_lock(root, deadline=time.monotonic() + 5):
    root.joinpath("holder-ready").write_text("locked")
    assert sys.stdin.read(1) == "x"
"""


def test_native_process_contention_preserves_readers_and_publication(tmp_path: Path):
    old = routing.publish_active(tmp_path, bind="127.0.0.1", port=61001)
    before = routing.routing_table_path(tmp_path).read_bytes()
    environment = dict(os.environ)
    source = str(Path(routing.__file__).resolve().parents[1])
    environment["PYTHONPATH"] = os.pathsep.join(
        part for part in (source, environment.get("PYTHONPATH", "")) if part
    )
    child = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=environment,
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )
    try:
        ready = tmp_path / "holder-ready"
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert child.poll() is None, "native routing holder exited before acquisition"
            assert time.monotonic() < deadline, "native routing holder did not acquire"
            time.sleep(0.01)

        assert routing.read_table(tmp_path, strict=True)["active"] == old.to_dict()
        started = time.monotonic()
        with pytest.raises(routing.RoutingLockTimeout):
            routing.publish_active(
                tmp_path, bind="127.0.0.1", port=61002, lock_deadline=started + 0.1,
            )
        elapsed = time.monotonic() - started
        assert 0.1 <= elapsed < 2
        assert child.poll() is None
        assert routing.routing_table_path(tmp_path).read_bytes() == before
        assert routing.read_active_endpoint(tmp_path, verify_listener=False) == old

        stdout, stderr = child.communicate(b"x", timeout=10)
        assert child.returncode == 0, (stdout, stderr)
        current = routing.publish_active(
            tmp_path, bind="127.0.0.1", port=61002,
            demote_existing=True, lock_deadline=time.monotonic() + 2,
        )
        assert current.generation == old.generation + 1
        assert routing.read_active_endpoint(tmp_path, verify_listener=False) == current
        assert routing.read_table(tmp_path, strict=True)["previous"] == old.to_dict()
    finally:
        if child.poll() is None:
            try:
                child.communicate(b"x", timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.communicate(timeout=5)
        assert child.poll() is not None


def test_native_lock_bad_path_is_not_contention(tmp_path: Path):
    (tmp_path / "active.lock").mkdir()
    started = time.monotonic()
    with pytest.raises(OSError) as caught:
        routing.publish_active(
            tmp_path, bind="127.0.0.1", port=61001,
            lock_deadline=started + 5,
        )
    assert not isinstance(caught.value, routing.RoutingLockTimeout)
    assert time.monotonic() - started < 2
    assert not routing.routing_table_path(tmp_path).exists()
